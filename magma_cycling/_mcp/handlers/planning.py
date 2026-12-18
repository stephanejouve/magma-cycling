"""Planning tool handlers."""

from __future__ import annotations

import json
import logging
import re
import subprocess
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING

from magma_cycling._mcp._utils import (
    compute_start_time,
    load_workout_descriptions,
    mcp_response,
    suppress_stdout_stderr,
)

if TYPE_CHECKING:
    from mcp.types import TextContent

logger = logging.getLogger(__name__)

__all__ = [
    "handle_weekly_planner",
    "handle_weekly_analysis",
    "handle_monthly_analysis",
    "handle_daily_sync",
    "handle_sync_recent_activities",
    "handle_end_of_week",
    "handle_update_session",
    "handle_list_weeks",
    "handle_get_metrics",
    "handle_get_week_details",
    "handle_modify_session_details",
    "handle_rename_session",
    "handle_create_session",
    "handle_delete_session",
]


def _parse_ai_workouts(raw_text: str, start_date: date) -> list[dict]:
    """Parse AI response into structured workout dicts.

    Args:
        raw_text: Raw AI response containing delimited workouts.
        start_date: Week start date (Monday) for computing session dates.

    Returns:
        List of dicts compatible with save_planning_json() format.
    """
    from magma_cycling.planning.models import WORKOUT_NAME_REGEX

    pattern = r"=== WORKOUT (.*?) ===\n(.*?)\n=== FIN WORKOUT ==="
    matches = re.findall(pattern, raw_text, re.DOTALL)

    workouts = []
    for workout_name, workout_content in matches:
        workout_name = workout_name.strip()

        # Parse structured name: S083-01-END-EnduranceDouce-V001
        name_match = WORKOUT_NAME_REGEX.match(workout_name)
        if not name_match:
            logger.warning(f"_parse_ai_workouts: skipping malformed name: {workout_name}")
            continue

        session_id = name_match.group(1)
        session_type = name_match.group(2)
        name = name_match.group(3)
        version = name_match.group(4)

        # Extract day number from session_id (e.g., S083-01 → 1)
        day_match = re.search(r"-(\d{2})", session_id)
        day_num = int(day_match.group(1)) if day_match else 1
        session_date = start_date + timedelta(days=day_num - 1)

        # Parse TSS and duration from content
        tss = 0
        duration = 0
        content_stripped = workout_content.strip()
        first_line = content_stripped.split("\n")[0] if content_stripped else ""

        # Pattern: "Endurance Base (60min, 45 TSS)" or "60 min" or "45 TSS"
        tss_match = re.search(r"(\d+)\s*TSS", first_line, re.IGNORECASE)
        if tss_match:
            tss = int(tss_match.group(1))
        dur_match = re.search(r"(\d+)\s*min", first_line, re.IGNORECASE)
        if dur_match:
            duration = int(dur_match.group(1))

        # Recalculate from blocks (source of truth)
        from magma_cycling.workout_parser import calculate_workout_duration

        calculated = calculate_workout_duration(content_stripped)
        if calculated is not None:
            duration = calculated

        workouts.append(
            {
                "session_id": session_id,
                "date": session_date.strftime("%Y-%m-%d"),
                "name": name,
                "type": session_type,
                "version": version,
                "tss_planned": tss,
                "duration_min": duration,
                "description": content_stripped,
                "status": "planned",
            }
        )

    return workouts


def _call_ai_provider(prompt: str, current_metrics: dict) -> str:
    """Call AI provider for weekly planning.

    Args:
        prompt: Full planning prompt to send.
        current_metrics: Current athlete metrics for system prompt.

    Returns:
        Raw AI response text.
    """
    from magma_cycling.ai_providers.factory import AIProviderFactory
    from magma_cycling.prompts.prompt_builder import build_prompt

    system_prompt, _ = build_prompt(
        mission="weekly_planning",
        current_metrics=current_metrics,
        workflow_data="",
    )

    analyzer = AIProviderFactory.create("mcp_direct", {})
    return analyzer.analyze_session(prompt, system_prompt=system_prompt)


async def handle_weekly_planner(args: dict) -> list[TextContent]:
    """Generate weekly training plan."""
    from magma_cycling.weekly_planner import WeeklyPlanner

    week_id = args["week_id"]
    start_date_str = args["start_date"]
    provider = args.get("provider", "prompt_only")
    force = args.get("force", False)

    start_date = datetime.strptime(start_date_str, "%Y-%m-%d").date()

    # Suppress all output to prevent JSON protocol pollution
    with suppress_stdout_stderr():
        from magma_cycling.paths import get_project_root

        planner = WeeklyPlanner(
            week_number=week_id, start_date=start_date, project_root=get_project_root()
        )

    # --- Guard: reject overwrite unless force=True ---
    existing_file = planner.planning_dir / f"week_planning_{week_id}.json"
    if existing_file.exists():
        if not force:
            return mcp_response(
                {
                    "error": "planning_exists",
                    "week_id": week_id,
                    "existing_file": str(existing_file),
                    "message": (
                        f"Planning {week_id} already exists. "
                        "Use force=true to overwrite (a backup will be created first)."
                    ),
                }
            )
        # force=True → backup before overwrite
        from magma_cycling.planning.control_tower import planning_tower

        with suppress_stdout_stderr():
            planning_tower.backup_system.backup_week_files(week_id)
        logger.info("Backup created for %s before forced overwrite", week_id)

    # Collect metrics
    with suppress_stdout_stderr():
        planner.current_metrics = planner.collect_current_metrics()
        planner.previous_week_bilan = planner.load_previous_week_bilan()
        planner.context_files = planner.load_context_files()

        # Generate prompt
        prompt = planner.generate_planning_prompt()

    result = {
        "week_id": week_id,
        "start_date": start_date_str,
        "status": "prompt_generated",
        "provider": provider,
        "prompt_length": len(prompt),
        "message": f"Planning prompt generated for {week_id}",
    }

    if provider == "mcp_direct":
        try:
            # 1. Call AI provider
            with suppress_stdout_stderr():
                raw_response = _call_ai_provider(prompt, planner.current_metrics)

            # 2. Save raw text to {week_id}_workouts.txt (with backup)
            from magma_cycling.planning.backup import safe_write

            workouts_file = planner.planning_dir / f"{week_id}_workouts.txt"
            safe_write(workouts_file, raw_response)

            # 3. Parse workouts
            workouts_data = _parse_ai_workouts(raw_response, start_date)

            if not workouts_data:
                # Fallback: return prompt for manual consumption
                result["status"] = "ai_parse_failed"
                result["prompt"] = prompt
                result["raw_response"] = raw_response[:2000]
                result["message"] = "AI responded but no workouts could be parsed"
            else:
                # 4. Save planning JSON via Control Tower
                with suppress_stdout_stderr():
                    planner.save_planning_json(workouts_data)

                result["status"] = "plan_generated"
                result["sessions_count"] = len(workouts_data)
                result["sessions"] = [
                    {
                        "session_id": w["session_id"],
                        "name": w["name"],
                        "type": w["type"],
                        "tss": w["tss_planned"],
                    }
                    for w in workouts_data
                ]
                result["workouts_file"] = str(workouts_file)
                result["message"] = f"Generated {len(workouts_data)}/7 sessions for {week_id}"
                if len(workouts_data) < 7:
                    result["warnings"] = [f"Only {len(workouts_data)}/7 workouts parsed"]

        except Exception as exc:
            logger.exception("mcp_direct: AI call failed")
            # Graceful fallback: return raw prompt
            result["status"] = "ai_error"
            result["error"] = str(exc)
            result["prompt"] = prompt
            result["message"] = f"AI call failed, prompt returned for manual use: {exc}"

    elif provider == "prompt_only":
        # Return full prompt for direct consumption by the MCP client (e.g., Claude).
        # No external API call — the AI client reads the prompt from the tool result,
        # generates 7 workouts, and writes them via modify-session-details.

        # Create skeleton planning JSON with 7 empty sessions so that
        # modify-session-details can find the file and update sessions.
        with suppress_stdout_stderr():
            planning_file = planner.save_planning_json(None)

        result["status"] = "prompt_ready"
        result["prompt"] = prompt
        result["planning_file"] = str(planning_file)
        result["sessions"] = [
            {"session_id": f"{week_id}-{d + 1:02d}", "status": "planned"} for d in range(7)
        ]
        result["next_steps"] = [
            "Read the prompt above and generate 7 structured workouts",
            f"Call modify-session-details for each session ({week_id}-01 to {week_id}-07)",
            "Call sync-week-to-calendar to upload to training calendar",
        ]

    elif provider == "clipboard":
        try:
            subprocess.run(["pbcopy"], input=prompt.encode("utf-8"), check=True)
            result["status"] = "copied_to_clipboard"
            result["message"] = f"Prompt ({len(prompt):,} chars) copied to clipboard for {week_id}"
        except Exception as e:
            result["status"] = "clipboard_error"
            result["message"] = f"Failed to copy to clipboard: {e}"
            result["prompt"] = prompt  # Fallback: return full prompt

        result["next_steps"] = [
            "Paste prompt into your AI provider (Cmd+V)",
            "Generate 7 workouts with === WORKOUT ... === delimiters",
            f"Save to {week_id}_workouts.txt",
            "Run upload-workouts to sync to training calendar",
        ]
    else:
        # Full prompt for AI providers — any MCP client can consume it
        result["prompt"] = prompt
        result["next_steps"] = [
            "Use the prompt field to generate 7 structured workouts",
            "Call modify-session-details for each session with the workout description",
            "Call sync-week-to-calendar to upload to training calendar",
        ]

    return mcp_response(result)


async def handle_weekly_analysis(args: dict) -> list[TextContent]:
    """Generate the 6 weekly report files (bilan_final, transition, …) for a given week.

    Wraps the legacy ``run_weekly_analysis`` (CLI ``weekly-analysis``) to expose
    its capability via MCP. Saves markdown files into
    ``<data_repo>/weekly-reports/<week_id>/``. AI clipboard side-effect from the
    legacy CLI is intentionally disabled (``ai_analysis=False``) — irrelevant in
    MCP context where the consumer (CD or another tool) drives any AI step.
    """
    from datetime import datetime as _dt

    from magma_cycling.workflows.workflow_weekly import run_weekly_analysis

    week_id = args["week_id"]
    start_date_str = args["start_date"]
    start_date = _dt.strptime(start_date_str, "%Y-%m-%d").date()

    with suppress_stdout_stderr():
        reports = run_weekly_analysis(
            week=week_id,
            start_date=start_date,
            ai_analysis=False,
        )

    return mcp_response(
        {
            "status": "success",
            "week_id": week_id,
            "start_date": start_date_str,
            "reports_generated": sorted(reports.keys()),
            "report_count": len(reports),
            "message": (
                f"Generated {len(reports)} weekly reports for {week_id} in "
                f"weekly-reports/{week_id}/"
            ),
        }
    )


async def handle_monthly_analysis(args: dict) -> list[TextContent]:
    """Generate monthly training analysis."""
    from magma_cycling.monthly_analysis import MonthlyAnalyzer

    month = args["month"]
    provider = args.get("provider", "mistral_api")
    no_ai = args.get("no_ai", False)

    # Suppress all output to prevent JSON protocol pollution
    with suppress_stdout_stderr():
        analyzer = MonthlyAnalyzer(month=month, provider=provider, no_ai=no_ai)
        report = analyzer.run()

    if not report:
        error = {"error": f"No planning data found for {month}"}
        return mcp_response(error)

    # Extract key metrics from report
    result = {
        "month": month,
        "report_length": len(report),
        "report": report,
    }

    return mcp_response(result)


async def handle_daily_sync(args: dict) -> list[TextContent]:
    """Sync with training platform (full pipeline: check, AI analysis, report)."""
    from magma_cycling.daily_sync import DailySync, calculate_current_week_info

    check_date_str = args.get("date")
    enable_ai = args.get("ai_analysis", True)

    if check_date_str:
        check_date = datetime.strptime(check_date_str, "%Y-%m-%d").date()
    else:
        check_date = date.today()

    # Auto-calculate week_id and start_date
    week_id = args.get("week_id")
    with suppress_stdout_stderr():
        calculated_week_id, calculated_start_date = calculate_current_week_info(check_date)
    if not week_id:
        week_id = calculated_week_id
    start_date = calculated_start_date

    # Setup paths
    from magma_cycling.config import get_data_config

    config = get_data_config()
    tracking_file = config.data_repo_path / "activities_tracking.json"
    reports_dir = config.data_repo_path / "daily-reports"

    # DailySync init may print AI provider info — suppress it
    with suppress_stdout_stderr():
        sync = DailySync(
            tracking_file=tracking_file,
            reports_dir=reports_dir,
            enable_ai_analysis=enable_ai,
            enable_auto_servo=False,
            verbose=False,
        )

    # Run full sync pipeline (check, AI analysis, update sessions, report)
    with suppress_stdout_stderr():
        sync.run(
            check_date=check_date,
            week_id=week_id,
            start_date=start_date,
        )

    # Re-read completed activities for response building (lightweight API GET)
    with suppress_stdout_stderr():
        _, completed_activities = sync.check_activities(check_date)
        activity_to_session_map = {}
        if completed_activities:
            activity_to_session_map = sync.update_completed_sessions(completed_activities)

    # Enrich result with activity details
    activities_details = []
    if completed_activities:
        for activity in completed_activities:
            if activity is None:
                continue
            activity_id = activity.get("id")
            activity_detail = {
                "activity_id": activity_id,
                "name": activity.get("name"),
                "type": activity.get("type"),
                "start_time": activity.get("start_date_local"),
                "tss": activity.get("icu_training_load"),
                "intensity_factor": activity.get("icu_intensity"),
                "duration_min": (
                    round(activity.get("moving_time", 0) / 60)
                    if activity.get("moving_time")
                    else None
                ),
                "distance_km": (
                    round(activity.get("distance", 0) / 1000, 1)
                    if activity.get("distance")
                    else None
                ),
                "average_watts": activity.get("average_watts"),
                "session_id": activity_to_session_map.get(activity_id),
            }
            activities_details.append(activity_detail)

    # Report file path
    report_file = reports_dir / f"daily_report_{check_date.isoformat()}.md"

    # AI provider info
    ai_provider = None
    if enable_ai and sync.ai_analyzer:
        ai_provider = type(sync.ai_analyzer).__name__

    result = {
        "date": check_date.isoformat(),
        "week_id": week_id,
        "completed_activities": len(completed_activities) if completed_activities else 0,
        "activities": activities_details,
        "ai_analysis": enable_ai and sync.ai_analyzer is not None,
        "ai_provider": ai_provider,
        "report_file": str(report_file) if report_file.exists() else None,
        "status": "completed",
        "message": f"Sync completed for {check_date.isoformat()}",
    }

    return mcp_response(result)


async def handle_update_session(args: dict) -> list[TextContent]:
    """Update session status."""
    from magma_cycling.config import create_intervals_client
    from magma_cycling.planning.control_tower import planning_tower

    week_id = args["week_id"]
    session_id = args["session_id"]
    new_status = args["status"]
    reason = args.get("reason")
    sync_to_intervals = args.get("sync", False)

    # Track if we found session and its old status
    session_found = False
    old_status = None
    intervals_id = None
    session_date = None
    session_name = None
    session_type = None
    session_version = None
    session_description = None
    session_tss = None
    session_duration = None

    # Suppress all output to prevent JSON protocol pollution
    with suppress_stdout_stderr():
        # Update via Control Tower
        with planning_tower.modify_week(
            week_id,
            requesting_script="mcp-server",
            reason=f"MCP: Update {session_id} to {new_status}: {reason or 'N/A'}",
        ) as plan:
            for session in plan.planned_sessions:
                if session.session_id == session_id:
                    old_status = session.status
                    intervals_id = session.intervals_id
                    session_date = session.session_date
                    session_name = session.name
                    session_type = session.session_type
                    session_version = session.version
                    session_description = session.description
                    session_tss = session.tss_planned
                    session_duration = session.duration_min

                    # PROTECTION: Never modify completed sessions in Intervals.icu
                    if sync_to_intervals and old_status == "completed":
                        raise ValueError(
                            f"Cannot sync session {session_id}: "
                            f"Status is 'completed'. Refusing to modify completed sessions."
                        )

                    # Invariant : skip_reason n'a de sens que pour skipped/
                    # cancelled/replaced. Pour pending/completed/planned/
                    # in_progress, le champ doit être None.
                    #
                    # ORDRE D'AFFECTATION CRITIQUE — model_validator(mode="after")
                    # sur Session se déclenche après chaque assignment et exige
                    # `status in (skipped, cancelled, replaced) → skip_reason
                    # not None`. Il faut donc inverser l'ordre selon la
                    # direction de la transition, sinon on plante sur un état
                    # transitoire incohérent (régression détectée par TNR
                    # preprod 2026-05-03 sur PR #309 v1).
                    if new_status in ("skipped", "cancelled", "replaced", "rest_day"):
                        # BT-040 : ``rest_day`` ajouté à la whitelist des
                        # transitions « non-exécution » qui persistent le
                        # ``reason`` dans ``skip_reason``. Avant BT-040,
                        # ``update-session(status=rest_day, reason=...)``
                        # tombait dans le path « actif » (else) qui clearait
                        # ``skip_reason`` — le reason était jeté silencieusement
                        # (même motif anti-doctrine BT-021 que le silent-drop
                        # sur completed fixé par BT-026 part 2, PR #469).
                        # Cas prod S100-04 : conversion affûtage J-2 avant
                        # course A Les Copains, raison perdue.
                        #
                        # NB : le validator ``validate_skip_reason`` n'exige
                        # skip_reason que pour skipped/cancelled/replaced. Sur
                        # rest_day, skip_reason reste optionnel — l'user peut
                        # convertir sans raison, ex. weekend hors calendrier.
                        # Vers état « interrompu » : set skip_reason AVANT status
                        # (sinon validator plante car status=skipped + reason=None).
                        if reason:
                            session.skip_reason = reason
                        # else : garde l'ancien skip_reason si la nouvelle
                        # transition reste dans le scope « interrompu » sans
                        # nouvelle raison explicite — pas d'écrasement
                        # silencieux.
                        session.status = new_status
                    else:
                        # BT-026 (part 2) : refus explicite du silent-drop de
                        # ``reason`` sur status=completed. Auparavant, un
                        # ``update-session(status=completed, reason="bilan...")``
                        # acceptait le paramètre puis le clearait dans la ligne
                        # ``session.skip_reason = None`` en dessous — le bilan
                        # disparaissait sans avertissement (motif anti-doctrine
                        # BT-021 découvert par Coach AI sur S106-06 le 2026-08-16).
                        #
                        # Choix : refus explicite plutôt que persistance dans
                        # un nouveau champ. Doctrine « un outil / une
                        # responsabilité » — le bilan post-completed doit
                        # passer par ``modify-session-details(description=...)``
                        # qui est déjà assouplit pour completed (BT-026 part 1
                        # déjà livrée). Zéro duplication sémantique
                        # description/completion_note à maintenir.
                        if new_status == "completed" and reason:
                            raise ValueError(
                                f"update-session does not persist `reason` for "
                                f"status=completed on session {session_id}. "
                                f"Use modify-session-details(week_id={week_id!r}, "
                                f"session_id={session_id!r}, description=...) "
                                f"to add a completion note — BT-026 allows "
                                f"descriptive updates on completed sessions."
                            )
                        # Vers état « actif » (pending/completed/etc.) : status
                        # AVANT clear skip_reason (sinon validator plante car
                        # status=skipped + skip_reason=None).
                        session.status = new_status
                        session.skip_reason = None
                    session_found = True
                    break

            if not session_found:
                raise ValueError(f"Session {session_id} not found in {week_id}")

        # Sync to Intervals.icu if requested
        sync_result = None
        if sync_to_intervals and session_found:
            try:
                client = create_intervals_client()

                if new_status in ("skipped", "cancelled", "replaced", "modified"):
                    # Delegate to CLI sync function which handles
                    # NOTE conversion (skipped/cancelled/replaced)
                    # and description update (modified) correctly.
                    # print() calls are captured by suppress_stdout_stderr().
                    from magma_cycling.update_session_status import (
                        sync_with_intervals,
                    )

                    session_info = {
                        "name": session_name,
                        "type": session_type,
                        "version": session_version,
                        "description": session_description,
                        "tss_planned": session_tss,
                        "duration_min": session_duration,
                    }

                    sync_ok = sync_with_intervals(
                        client=client,
                        session_id=session_id,
                        session_date=str(session_date),
                        new_status=new_status,
                        reason=reason,
                        session_info=session_info,
                    )

                    status_label = {
                        "skipped": "SAUTÉE",
                        "cancelled": "ANNULÉE",
                        "replaced": "REMPLACÉE",
                        "modified": "modified",
                    }.get(new_status, new_status)

                    if sync_ok:
                        sync_result = (
                            f"Converted Intervals.icu event to NOTE "
                            f"[{status_label}] for {session_id}"
                        )
                    else:
                        sync_result = f"Failed to convert Intervals.icu event " f"for {session_id}"

                else:
                    # For planned/uploaded/pending: WORKOUT create/update
                    start_time = compute_start_time(session_date, session_id)
                    intervals_name = (
                        f"{session_id}-{session_type}-" f"{session_name}-{session_version}"
                    )

                    # Load full workout description from {week_id}_workouts.txt
                    # Fallback to short session_description if not found
                    full_descriptions = load_workout_descriptions(week_id)
                    full_desc = full_descriptions.get(intervals_name, session_description)

                    event_data = {
                        "category": "WORKOUT",
                        "type": "VirtualRide",
                        "name": intervals_name,
                        "description": full_desc,
                        "start_date_local": f"{session_date}T{start_time}",
                    }

                    if intervals_id:
                        client.update_event(intervals_id, event_data)
                        sync_result = f"Updated Intervals.icu event {intervals_id}"
                    else:
                        created = client.create_event(event_data)
                        if created and "id" in created:
                            new_intervals_id = created["id"]
                            with planning_tower.modify_week(
                                week_id,
                                requesting_script="mcp-server",
                                reason=(
                                    f"MCP: Save Intervals.icu ID "
                                    f"{new_intervals_id} for {session_id}"
                                ),
                            ) as plan:
                                for session in plan.planned_sessions:
                                    if session.session_id == session_id:
                                        session.intervals_id = new_intervals_id
                                        break
                            sync_result = f"Created Intervals.icu event {new_intervals_id}"
                        else:
                            sync_result = "Failed to create Intervals.icu event"

            except Exception as e:
                sync_result = f"Sync error: {str(e)}"

    result = {
        "week_id": week_id,
        "session_id": session_id,
        "status": new_status,
        "reason": reason,
        "message": f"Session {session_id} updated to {new_status}",
        "synced": sync_to_intervals,
        "sync_result": sync_result if sync_to_intervals else None,
    }

    return mcp_response(result)


async def handle_finalize_week_planning(args: dict) -> list[TextContent]:
    """BT-051 : handshake explicite qui gèle ``tss_target_initial``.

    Pattern write-once (spec Coach AI 2026-08-17). Réquisits :

    - La semaine doit exister (planning file présent)
    - La semaine ne doit pas être déjà finalisée (``finalized_at is None``)
    - Au moins une session active (statut hors ``rest_day``/``skipped``/``cancelled``)
    - La somme active doit être >0 (refuse une intention à zéro)

    Effet : write dans le fichier week_planning_SXXX.json de :

    - ``tss_target_initial = sum(sessions actives à cet instant)``
    - ``tss_target_current = même valeur`` (synchro à la finalisation)
    - ``finalized_at = datetime.now()`` (timestamp du handshake)

    Une réouverture (second appel) est **refusée** avec un message
    explicite indiquant la valeur figée et sa date. Aucun mécanisme
    de réouverture en v1 (décision Coach AI : « si le plan change
    après finalisation, c'est ce que le drift doit montrer »).
    """
    from datetime import datetime

    from magma_cycling.analyzers.tss_target import CANCELLED_STATUSES
    from magma_cycling.planning.control_tower import planning_tower

    week_id = args["week_id"]

    try:
        # Lecture d'abord pour valider les préconditions AVANT de prendre
        # la permission de modif (évite un backup inutile en cas de refus).
        plan = planning_tower.read_week(week_id)

        # Précondition 1 : idempotence — refus si déjà finalisée
        if plan.finalized_at is not None:
            error = {
                "error": (
                    f"Week {week_id} is already finalized "
                    f"(tss_target_initial={plan.tss_target_initial} "
                    f"at {plan.finalized_at.isoformat()})"
                ),
                "week_id": week_id,
                "tss_target_initial": plan.tss_target_initial,
                "finalized_at": plan.finalized_at.isoformat(),
                "hint": (
                    "L'intention initiale est immuable par design. Aucun mécanisme "
                    "de réouverture en v1 : si le plan change après finalisation, "
                    "le drift (tss_target_current - tss_target_initial) traduit "
                    "ces changements."
                ),
            }
            return mcp_response(error)

        # Précondition 2 : sessions actives disponibles
        active_sessions = [s for s in plan.planned_sessions if s.status not in CANCELLED_STATUSES]
        if not active_sessions:
            error = {
                "error": f"Week {week_id} has no active sessions to finalize",
                "week_id": week_id,
                "total_sessions": len(plan.planned_sessions),
                "hint": (
                    "Impossible de finaliser une semaine vide ou 100 % annulée. "
                    "Créer au moins une session active (statut hors rest_day/"
                    "skipped/cancelled) avant finalisation."
                ),
            }
            return mcp_response(error)

        # Précondition 3 : intention non-nulle
        initial = sum(s.tss_planned or 0 for s in active_sessions)
        if initial == 0:
            error = {
                "error": (
                    f"Week {week_id} active sessions all have tss_planned=0 — "
                    "cannot finalize with zero intention"
                ),
                "week_id": week_id,
                "active_sessions_count": len(active_sessions),
                "hint": (
                    "Renseigner tss_planned > 0 sur au moins une session active "
                    "avant finalisation (via modify-session-details)."
                ),
            }
            return mcp_response(error)

        # Toutes les préconditions passent — écriture du handshake via
        # modify_week (backup automatique + audit log).
        finalized_at = datetime.now()
        with planning_tower.modify_week(
            week_id,
            requesting_script="finalize-week-planning",
            reason=(
                f"BT-051 handshake: freeze tss_target_initial={initial} "
                f"({len(active_sessions)} active sessions)"
            ),
        ) as plan_w:
            plan_w.tss_target_initial = initial
            plan_w.tss_target_current = initial  # synchro à la finalisation
            plan_w.finalized_at = finalized_at

        result = {
            "status": "success",
            "week_id": week_id,
            "tss_target_initial": initial,
            "tss_target_current": initial,
            "finalized_at": finalized_at.isoformat(),
            "active_sessions_count": len(active_sessions),
            "message": (
                f"✅ Week {week_id} finalized: tss_target_initial={initial} "
                f"(sum of {len(active_sessions)} active sessions)"
            ),
        }
        return mcp_response(result)

    except FileNotFoundError:
        error = {
            "error": f"Week {week_id} planning file not found",
            "week_id": week_id,
            "hint": "Créer la semaine via weekly-planner avant finalisation.",
        }
        return mcp_response(error)
    except Exception as e:
        error = {
            "error": f"Failed to finalize week {week_id}: {str(e)}",
            "week_id": week_id,
        }
        return mcp_response(error)


async def handle_list_weeks(args: dict) -> list[TextContent]:
    """List available weekly plannings."""
    from magma_cycling.config import get_data_config

    config = get_data_config()
    planning_dir = config.week_planning_dir

    limit = args.get("limit", 10)
    recent = args.get("recent", True)

    planning_files = sorted(planning_dir.glob("week_planning_S*.json"))

    if recent:
        planning_files = planning_files[::-1]

    weeks = []
    for planning_file in planning_files[:limit]:
        try:
            with open(planning_file, encoding="utf-8") as f:
                data = json.load(f)

            weeks.append(
                {
                    "week_id": data.get("week_id"),
                    "start_date": data.get("start_date"),
                    "end_date": data.get("end_date"),
                    "tss_target": data.get("tss_target", 0),
                    "sessions": len(data.get("planned_sessions", [])),
                }
            )
        except Exception:
            continue

    result = {
        "total_found": len(weeks),
        "showing": min(limit, len(weeks)),
        "weeks": weeks,
    }

    return mcp_response(result)


def _tsb(wellness: dict) -> float | None:
    """TSB (forme) d'une journée de wellness Intervals (BT-062).

    La wellness Intervals porte ``ctl`` et ``atl`` mais pas de ``tsb`` :
    la lire seule donnait toujours ``null``. Valeur fournie si présente,
    sinon ``ctl - atl`` ; ``None`` si l'une des deux manque (pas de 0
    inventé).
    """
    tsb = wellness.get("tsb")
    if tsb is not None:
        return tsb
    ctl, atl = wellness.get("ctl"), wellness.get("atl")
    if ctl is None or atl is None:
        return None
    return round(ctl - atl, 1)


async def handle_get_metrics(args: dict) -> list[TextContent]:
    """Get current training metrics."""
    from magma_cycling.api.intervals_client import IntervalsClient
    from magma_cycling.config import get_intervals_config

    config = get_intervals_config()
    client = IntervalsClient(athlete_id=config.athlete_id, api_key=config.api_key)

    # Get latest wellness data
    today = date.today()
    oldest = (today - timedelta(days=7)).isoformat()
    newest = today.isoformat()

    wellness_data = client.get_wellness(oldest=oldest, newest=newest)

    if wellness_data:
        latest = wellness_data[-1]  # Most recent
        result = {
            "date": latest.get("id"),
            "ctl": latest.get("ctl"),
            "atl": latest.get("atl"),
            "tsb": _tsb(latest),
            "rampRate": latest.get("rampRate"),
            "ctlLoad": latest.get("ctlLoad"),
            "atlLoad": latest.get("atlLoad"),
        }
    else:
        result = {"error": "No wellness data found"}

    return mcp_response(result)


async def handle_get_week_details(args: dict) -> list[TextContent]:
    """Get detailed information about a specific week planning."""
    from magma_cycling.planning.control_tower import planning_tower

    week_id = args["week_id"]

    try:
        # Suppress all output to prevent JSON protocol pollution
        with suppress_stdout_stderr():
            # Read planning via Control Tower
            plan = planning_tower.read_week(week_id)

        # Convert to dict for JSON serialization
        result = {
            "week_id": plan.week_id,
            "start_date": str(plan.start_date),
            "end_date": str(plan.end_date),
            "athlete_id": plan.athlete_id,
            "tss_target": plan.tss_target,
            "created_at": str(plan.created_at),
            "last_updated": str(plan.last_updated),
            "version": plan.version,
            "sessions": [
                {
                    "session_id": session.session_id,
                    "date": str(session.session_date),
                    "name": session.name,
                    "type": session.session_type,
                    "version": session.version,
                    "tss_planned": session.tss_planned,
                    "duration_min": session.duration_min,
                    "description": session.description,
                    "status": session.status,
                    "intervals_id": session.intervals_id,
                    "skip_reason": session.skip_reason,
                }
                for session in plan.planned_sessions
            ],
        }

        return mcp_response(result)

    except FileNotFoundError:
        error = {"error": f"Planning file not found for week {week_id}"}
        return mcp_response(error)
    except Exception as e:
        error = {"error": f"Error reading planning: {str(e)}"}
        return mcp_response(error)


async def handle_modify_session_details(args: dict) -> list[TextContent]:
    """Modify detailed information of a training session."""
    from magma_cycling.planning.control_tower import planning_tower

    week_id = args["week_id"]
    session_id = args["session_id"]

    # Extract optional fields
    name = args.get("name")
    session_type = args.get("type")
    description = args.get("description")
    tss_planned = args.get("tss_planned")
    duration_min = args.get("duration_min")

    # Build modification summary
    modifications = []
    if name:
        modifications.append(f"name={name}")
    if session_type:
        modifications.append(f"type={session_type}")
    if description:
        modifications.append("description updated")
    if tss_planned is not None:
        modifications.append(f"TSS={tss_planned}")
    if duration_min is not None:
        modifications.append(f"duration={duration_min}min")

    modification_summary = ", ".join(modifications) if modifications else "no changes"

    try:
        # Suppress all output to prevent JSON protocol pollution
        with suppress_stdout_stderr():
            # Modify via Control Tower
            with planning_tower.modify_week(
                week_id,
                requesting_script="mcp-server",
                reason=f"MCP: Modify {session_id} details - {modification_summary}",
            ) as plan:
                session_found = False
                for session in plan.planned_sessions:
                    if session.session_id == session_id:
                        # BT-026 : le verrou completed distingue les champs
                        # DESCRIPTIFS (name, description, type sous condition)
                        # des champs de CHARGE (tss_planned, duration_min).
                        # Les descriptifs sont éditables post-completed
                        # (documentation légitime a posteriori — cas nominal
                        # phase rééducation quand la charge se constate au
                        # lieu de se prescrire). Les champs de charge restent
                        # protégés (falsification de l'historique).
                        #
                        # `type` = descriptif AVEC condition (Coach AI) :
                        # refus si le nouveau type impose une contrainte
                        # que les valeurs de charge en place violent.
                        # Concrètement END→KIN avec tss_planned != 0 →
                        # échec, on ne corrige pas un libellé en modifiant
                        # silencieusement la charge historique.
                        #
                        # Traçabilité : log valeur avant/après pour chaque
                        # modification descriptif post-completed (audit_log
                        # planning_tower existant + logger.info explicite).
                        if session.status == "completed":
                            from magma_cycling.planning.models import (
                                OFF_BIKE_SESSION_TYPES,
                            )

                            charge_fields = {}
                            if tss_planned is not None:
                                charge_fields["tss_planned"] = tss_planned
                            if duration_min is not None:
                                charge_fields["duration_min"] = duration_min
                            if charge_fields:
                                raise ValueError(
                                    f"⛔ PROTECTION: Cannot modify charge fields "
                                    f"{list(charge_fields)} on completed session "
                                    f"{session_id}. Charge fields are protected to "
                                    f"preserve training history. Descriptive fields "
                                    f"(name, description, type) remain editable."
                                )

                            # Condition sur type change: refus si nouveau type
                            # impose contrainte violée par valeurs en place.
                            if (
                                session_type
                                and session_type in OFF_BIKE_SESSION_TYPES
                                and session.tss_planned != 0
                            ):
                                raise ValueError(
                                    f"⛔ PROTECTION: Cannot change type to "
                                    f"{session_type} on completed session "
                                    f"{session_id} — {session_type} requires "
                                    f"tss_planned=0 but current is "
                                    f"{session.tss_planned}. On ne corrige pas "
                                    f"un libellé en modifiant silencieusement "
                                    f"la charge historique."
                                )

                            # Log traçabilité BT-026: modification descriptif
                            # post-completed = ce qui peut réécrire de
                            # l'historique doit être bruyant (principe BT-021).
                            _before = {
                                "name": session.name,
                                "description": (session.description or "")[:60],
                                "type": session.session_type,
                            }
                            _after_desc = {
                                "name": name if name else _before["name"],
                                "description": (description or _before["description"])[:60],
                                "type": session_type if session_type else _before["type"],
                            }
                            logger.info(
                                "BT-026: descriptive modification on completed "
                                "session %s | before=%s | after=%s",
                                session_id,
                                _before,
                                _after_desc,
                            )
                            # Fall through to the actual mutation below —
                            # charge fields have been rejected upfront.

                        # Off-bike (KIN, INJ) constraint: check the RESULTING
                        # (type, tss) tuple before mutating, so we return a
                        # clean message instead of Pydantic's
                        # validate_assignment blowing up mid-way.
                        from magma_cycling.planning.models import (
                            OFF_BIKE_SESSION_TYPES,
                        )

                        final_type = session_type if session_type else session.session_type
                        final_tss = tss_planned if tss_planned is not None else session.tss_planned
                        if final_type in OFF_BIKE_SESSION_TYPES and final_tss != 0:
                            raise ValueError(
                                f"{final_type} session must have tss_planned=0 "
                                f"(would become {final_tss}). "
                                f"{final_type} is an off-bike session type "
                                "(KIN=kinésithérapie / renfo / mobilité, "
                                "INJ=blessure aiguë) with no training stress "
                                "contribution."
                            )

                        # Update fields if provided. NOTE: with
                        # validate_assignment=True, order matters when the KIN
                        # constraint is at play — apply tss_planned BEFORE
                        # session_type so a transition to KIN (which requires
                        # tss=0) does not fire against a stale non-zero tss.
                        if name:
                            session.name = name
                        if tss_planned is not None:
                            session.tss_planned = tss_planned
                        if session_type:
                            session.session_type = session_type
                        if description:
                            session.description = description
                            # Auto-recalculate duration from blocks if not explicitly provided
                            if duration_min is None:
                                from magma_cycling.workout_parser import (
                                    calculate_workout_duration,
                                )

                                calculated = calculate_workout_duration(description)
                                if calculated is not None:
                                    session.duration_min = calculated
                                    modifications.append(f"duration={calculated}min (auto)")
                        if duration_min is not None:
                            session.duration_min = duration_min

                        # Capture session attrs for workouts.txt update
                        if description:
                            _wt_intervals_name = (
                                f"{session_id}-{session.session_type}-"
                                f"{session.name}-{session.version}"
                            )

                        # Capture state for post-save type validation
                        _val_type = session.session_type
                        _val_desc = session.description or ""
                        _val_tss = session.tss_planned

                        session_found = True
                        break

                if not session_found:
                    raise ValueError(f"Session {session_id} not found in {week_id}")

            # Propagate description to workouts.txt (outside modify_week lock)
            if description:
                from magma_cycling.workout_parser import update_workouts_file

                update_workouts_file(week_id, _wt_intervals_name, description)
                modifications.append("workouts_txt_updated")

        # Semantic type validation (non-blocking, uses captured state)
        type_warnings = None
        try:
            from magma_cycling.utils.type_validator import validate_session_type

            validation = validate_session_type(_val_type, _val_desc, _val_tss)
            if not validation.valid:
                type_warnings = {
                    "warnings": validation.warnings,
                    "suggested_type": validation.suggested_type,
                }
        except Exception as e:
            logger.debug("Type validation skipped: %s", e)

        result = {
            "status": "success",
            "week_id": week_id,
            "session_id": session_id,
            "modifications": modifications,
            "message": f"Session {session_id} updated successfully",
        }
        if type_warnings:
            result["type_validation"] = type_warnings

        return mcp_response(result)

    except FileNotFoundError:
        error = {"error": f"Planning file not found for week {week_id}"}
        return mcp_response(error)
    except ValueError as e:
        error = {"error": str(e)}
        return mcp_response(error)
    except Exception as e:
        error = {"error": f"Error modifying session: {str(e)}"}
        return mcp_response(error)


async def handle_rename_session(args: dict) -> list[TextContent]:
    """Rename a session_id within a weekly plan."""
    from magma_cycling.config import create_intervals_client
    from magma_cycling.planning.control_tower import planning_tower
    from magma_cycling.planning.models import SESSION_ID_REGEX

    week_id = args["week_id"]
    session_id = args["session_id"]
    new_session_id = args["new_session_id"]
    sync_remote = args.get("sync_remote", True)

    # Validate format
    if not SESSION_ID_REGEX.match(new_session_id):
        error = {
            "error": f"Invalid session_id format: '{new_session_id}'. " f"Expected: S###-##[a-z]"
        }
        return mcp_response(error)

    # Validate same week
    new_week = new_session_id.split("-")[0]
    if new_week != week_id:
        error = {
            "error": f"Cannot rename across weeks: "
            f"{session_id} ({week_id}) → {new_session_id} ({new_week})"
        }
        return mcp_response(error)

    remote_updated = False
    old_intervals_name = None
    new_intervals_name = None
    intervals_id = None
    session_date = None

    try:
        with suppress_stdout_stderr():
            with planning_tower.modify_week(
                week_id,
                requesting_script="mcp-server",
                reason=f"MCP: Rename {session_id} → {new_session_id}",
            ) as plan:
                # Find session
                session = None
                for s in plan.planned_sessions:
                    if s.session_id == session_id:
                        session = s
                        break
                if not session:
                    raise ValueError(f"Session {session_id} not found in {week_id}")

                # Protect completed sessions
                if session.status == "completed":
                    raise ValueError(
                        f"⛔ PROTECTION: Cannot rename {session_id} — " f"status is 'completed'"
                    )

                # Check uniqueness
                for s in plan.planned_sessions:
                    if s.session_id == new_session_id:
                        raise ValueError(f"Session {new_session_id} already exists in {week_id}")

                # Build intervals names for reference
                old_intervals_name = (
                    f"{session_id}-{session.session_type}-" f"{session.name}-{session.version}"
                )

                # Rename
                session.session_id = new_session_id

                new_intervals_name = (
                    f"{new_session_id}-{session.session_type}-" f"{session.name}-{session.version}"
                )
                intervals_id = session.intervals_id
                session_date = session.session_date

        # Sync remote if needed (outside modify_week to avoid long lock)
        if sync_remote and intervals_id:
            try:
                client = create_intervals_client()
                new_start_time = compute_start_time(session_date, new_session_id)
                client.update_event(
                    intervals_id,
                    {
                        "name": new_intervals_name,
                        "start_date_local": f"{session_date}T{new_start_time}",
                    },
                )
                remote_updated = True
            except Exception as e:
                partial = {
                    "status": "partial",
                    "message": f"Session renamed locally but remote update failed: {e}",
                    "week_id": week_id,
                    "old_session_id": session_id,
                    "new_session_id": new_session_id,
                }
                return mcp_response(partial)

        result = {
            "status": "success",
            "week_id": week_id,
            "old_session_id": session_id,
            "new_session_id": new_session_id,
            "old_intervals_name": old_intervals_name,
            "new_intervals_name": new_intervals_name,
            "remote_updated": remote_updated,
            "intervals_id": intervals_id,
        }
        return mcp_response(result)

    except FileNotFoundError:
        error = {"error": f"Planning file not found for week {week_id}"}
        return mcp_response(error)
    except ValueError as e:
        error = {"error": str(e)}
        return mcp_response(error)
    except Exception as e:
        error = {"error": f"Error renaming session: {str(e)}"}
        return mcp_response(error)


async def handle_create_session(args: dict) -> list[TextContent]:
    """Create a new training session."""
    from datetime import datetime

    from magma_cycling.planning.control_tower import planning_tower
    from magma_cycling.planning.models import Session

    week_id = args["week_id"]
    session_date_str = args["session_date"]
    session_date = datetime.strptime(session_date_str, "%Y-%m-%d").date()

    # Extract optional fields with defaults
    name = args.get("name", "NewSession")
    session_type = args.get("type", "END")
    description = args.get("description", "À définir")
    tss_planned = args.get("tss_planned", 0)
    duration_min = args.get("duration_min", 0)

    # Off-bike sessions (KIN, INJ) carry no training load — reject explicitly
    # at the handler boundary so the caller gets a clear message (Pydantic
    # backstop remains).
    from magma_cycling.planning.models import OFF_BIKE_SESSION_TYPES

    if session_type in OFF_BIKE_SESSION_TYPES and tss_planned != 0:
        error = {
            "error": (
                f"{session_type} session must have tss_planned=0 "
                f"(got {tss_planned}). "
                f"{session_type} is an off-bike session type "
                "(KIN=kinésithérapie / renfo / mobilité, INJ=blessure aiguë) "
                "with no training stress contribution."
            )
        }
        return mcp_response(error)

    try:
        # Suppress all output to prevent JSON protocol pollution
        with suppress_stdout_stderr():
            # Modify via Control Tower
            with planning_tower.modify_week(
                week_id,
                requesting_script="mcp-server",
                reason=f"MCP: Create new session on {session_date_str} - {name}",
            ) as plan:
                # Generate session_id
                # Find day of week (Monday=0, Sunday=6)
                day_num = session_date.weekday()
                day_index = day_num + 1  # Convert to 1-based (Monday=1, Sunday=7)

                # Find existing sessions on this date
                existing_sessions = [
                    s for s in plan.planned_sessions if s.session_date == session_date
                ]

                if not existing_sessions:
                    # First session for this day
                    session_id = f"{week_id}-{day_index:02d}"
                else:
                    # Multiple sessions - add letter suffix
                    # Find next available letter (a, b, c, etc.)
                    existing_suffixes = []
                    for s in existing_sessions:
                        # Extract suffix from session_id (e.g., "S081-06a" -> "a")
                        if len(s.session_id.split("-")[1]) > 2:
                            suffix = s.session_id.split("-")[1][2]
                            existing_suffixes.append(suffix)

                    if not existing_suffixes:
                        # First session has no suffix, second gets 'a'
                        session_id = f"{week_id}-{day_index:02d}a"
                    else:
                        # Find next letter
                        next_letter = chr(ord(max(existing_suffixes)) + 1)
                        session_id = f"{week_id}-{day_index:02d}{next_letter}"

                # Create new session
                new_session = Session(
                    session_id=session_id,
                    date=session_date,
                    name=name,
                    type=session_type,
                    version="V001",
                    tss_planned=tss_planned,
                    duration_min=duration_min,
                    description=description,
                    status="planned",
                )

                # Add to plan (insert in chronological order)
                plan.planned_sessions.append(new_session)
                plan.planned_sessions.sort(key=lambda s: (s.session_date, s.session_id))

        result = {
            "status": "success",
            "week_id": week_id,
            "session_id": session_id,
            "session_date": session_date_str,
            "name": name,
            "type": session_type,
            "message": f"Session {session_id} created successfully",
        }

        return mcp_response(result)

    except FileNotFoundError:
        error = {"error": f"Planning file not found for week {week_id}"}
        return mcp_response(error)
    except Exception as e:
        error = {"error": f"Error creating session: {str(e)}"}
        return mcp_response(error)


async def handle_delete_session(args: dict) -> list[TextContent]:
    """Delete a training session."""
    from magma_cycling.planning.control_tower import planning_tower

    week_id = args["week_id"]
    session_id = args["session_id"]

    try:
        # Suppress all output to prevent JSON protocol pollution
        with suppress_stdout_stderr():
            # Modify via Control Tower
            with planning_tower.modify_week(
                week_id,
                requesting_script="mcp-server",
                reason=f"MCP: Delete session {session_id}",
            ) as plan:
                # Find and remove session
                session_found = False
                for i, session in enumerate(plan.planned_sessions):
                    if session.session_id == session_id:
                        # PROTECTION 1: Refuse to delete completed sessions
                        if session.status == "completed":
                            raise ValueError(
                                f"⛔ PROTECTION: Cannot delete session {session_id} - "
                                f"Status is 'completed'. Completed sessions are protected from deletion."
                            )

                        # PROTECTION 2: Warn about deleting synced sessions
                        if session.intervals_id:
                            raise ValueError(
                                f"⛔ PROTECTION: Cannot delete session {session_id} - "
                                f"Has intervals_id={session.intervals_id}. "
                                f"Session is synced with Intervals.icu. "
                                f"Delete from Intervals.icu first or use force parameter."
                            )

                        plan.planned_sessions.pop(i)
                        session_found = True
                        break

                if not session_found:
                    raise ValueError(f"Session {session_id} not found in {week_id}")

        result = {
            "status": "success",
            "week_id": week_id,
            "session_id": session_id,
            "message": f"Session {session_id} deleted successfully",
        }

        return mcp_response(result)

    except FileNotFoundError:
        error = {"error": f"Planning file not found for week {week_id}"}
        return mcp_response(error)
    except ValueError as e:
        error = {"error": str(e)}
        return mcp_response(error)
    except Exception as e:
        error = {"error": f"Error deleting session: {str(e)}"}
        return mcp_response(error)


async def handle_sync_recent_activities(args: dict) -> list[TextContent]:
    """Detect new completed activities and trigger the post-session chain.

    On-demand MCP equivalent of the legacy LaunchAgent ``session-monitor``
    (poller every 20 min). Detects new cycling activities for the day, and
    if found, triggers the chain : daily-sync + check-workout-adherence
    (weekly_alert) + pid-daily-evaluation (7 days).

    Detection logic (from legacy session-monitor) :
    1. Read today's planned sessions
    2. Count actionable (status not in completed/cancelled/skipped/rest_day)
    3. Get cycling activities (Ride/VirtualRide) from Intervals.icu for today
    4. New activity = activities count > completed sessions count
    5. If new → trigger chain. Else → no_new_activity (no-op).

    Use ``force=true`` to bypass detection and run the chain unconditionally.

    Note : end-of-week (Sunday) is handled by the dedicated end-of-week MCP
    handler — not chained here.
    """
    from datetime import datetime as _dt

    from magma_cycling.config import create_intervals_client
    from magma_cycling.daily_sync import calculate_current_week_info
    from magma_cycling.planning.control_tower import planning_tower
    from magma_cycling.planning.models import OFF_BIKE_SESSION_TYPES

    date_str = args.get("date")
    force = args.get("force", False)

    today = _dt.strptime(date_str, "%Y-%m-%d").date() if date_str else _dt.now().date()

    # --- Detection (skipped if force=true) ---
    if not force:
        with suppress_stdout_stderr():
            week_id, _start_date = calculate_current_week_info(today)
            try:
                plan = planning_tower.read_week(week_id)
            except FileNotFoundError:
                return mcp_response(
                    {
                        "status": "no_planning",
                        "date": today.isoformat(),
                        "week_id": week_id,
                        "message": f"No planning file for {week_id}, nothing to sync.",
                    }
                )

            # Off-bike sessions (KIN, INJ) never generate cycling activities on
            # Intervals.icu, so they must not participate in the "activities vs
            # completed sessions" detection logic — otherwise they would inflate
            # actionable/waiting_ids and mask legitimate no_new_activity states.
            todays_sessions = [
                s
                for s in plan.planned_sessions
                if s.session_date == today and s.session_type not in OFF_BIKE_SESSION_TYPES
            ]
            terminal = ("completed", "cancelled", "skipped", "rest_day")
            actionable = [s for s in todays_sessions if s.status not in terminal]
            completed_count = sum(1 for s in todays_sessions if s.status == "completed")

            if not todays_sessions:
                return mcp_response(
                    {
                        "status": "no_session_today",
                        "date": today.isoformat(),
                        "message": "No planned session today, nothing to sync.",
                    }
                )

            if not actionable:
                return mcp_response(
                    {
                        "status": "all_terminal",
                        "date": today.isoformat(),
                        "message": "All sessions in terminal state, already processed.",
                    }
                )

            try:
                client = create_intervals_client()
                date_iso = today.isoformat()
                activities = client.get_activities(oldest=date_iso, newest=date_iso)
                cycling = [
                    a
                    for a in activities
                    if a.get("type") in ("Ride", "VirtualRide")
                    and not a.get("icu_ignore_time", False)
                ]
            except Exception as exc:
                return mcp_response(
                    {
                        "status": "error",
                        "message": f"Error querying Intervals.icu: {exc}",
                    }
                )

            if len(cycling) <= completed_count:
                waiting_ids = [s.session_id for s in actionable]
                return mcp_response(
                    {
                        "status": "no_new_activity",
                        "date": today.isoformat(),
                        "activities_count": len(cycling),
                        "completed_count": completed_count,
                        "waiting": waiting_ids,
                        "message": (
                            f"No new activity beyond already-completed sessions "
                            f"({len(cycling)} activities, {completed_count} completed)."
                        ),
                    }
                )

    # --- Chain trigger ---
    chain_results: dict[str, dict] = {}

    # Step 1 : daily-sync
    try:
        await handle_daily_sync({"date": today.isoformat()})
        chain_results["daily_sync"] = {"status": "ok"}
    except Exception as exc:
        chain_results["daily_sync"] = {"status": "error", "error": str(exc)}

    # Step 2 : check-workout-adherence (weekly_alert)
    try:
        from magma_cycling._mcp.handlers.analysis import handle_check_workout_adherence

        await handle_check_workout_adherence({"mode": "weekly_alert"})
        chain_results["adherence"] = {"status": "ok"}
    except Exception as exc:
        chain_results["adherence"] = {"status": "error", "error": str(exc)}

    # Step 3 : pid-daily-evaluation
    try:
        from magma_cycling._mcp.handlers.analysis import handle_pid_daily_evaluation

        await handle_pid_daily_evaluation({"mode": "daily", "days_back": 7})
        chain_results["pid_evaluation"] = {"status": "ok"}
    except Exception as exc:
        chain_results["pid_evaluation"] = {"status": "error", "error": str(exc)}

    return mcp_response(
        {
            "status": "chain_executed",
            "date": today.isoformat(),
            "force": force,
            "chain": chain_results,
            "message": (
                "Post-session chain executed (daily-sync + adherence + pid-evaluation). "
                "Note: end-of-week is a separate handler if needed."
            ),
        }
    )


async def handle_end_of_week(args: dict) -> list[TextContent]:
    """End-of-week orchestrator — wraps EndOfWeekWorkflow.

    Composes the 7-step Sunday workflow : weekly-analysis (6 bilan files) +
    PID evaluation + monthly-analysis if month transition + weekly-planner
    for next week + AI workouts generation + upload to Intervals.icu + save
    planning JSON. Idempotent via marker .eow_done_{week_completed}.

    auto_calculate=True (default) infers week_completed/week_next from
    today's date via calculate_weekly_transition. Set false to override.

    provider=mcp_direct uses the MCP host LLM (Claude Desktop) for AI
    workouts generation. clipboard mode is interactive (legacy CLI flow,
    not suitable for MCP).
    """
    from magma_cycling.workflows.end_of_week import (
        EndOfWeekWorkflow,
        calculate_weekly_transition,
    )

    auto_calculate = args.get("auto_calculate", True)
    provider = args.get("provider", "mcp_direct")
    dry_run = args.get("dry_run", False)
    archive = args.get("archive", False)

    if auto_calculate:
        week_completed, week_next, _completed_start, _next_start = calculate_weekly_transition()
    else:
        week_completed = args.get("week_completed")
        week_next = args.get("week_next")
        if not week_completed or not week_next:
            return mcp_response(
                {
                    "status": "error",
                    "message": (
                        "auto_calculate=false requires both week_completed "
                        "and week_next args (e.g. S091 and S092)."
                    ),
                }
            )

    with suppress_stdout_stderr():
        workflow = EndOfWeekWorkflow(
            week_completed=week_completed,
            week_next=week_next,
            provider=provider,
            dry_run=dry_run,
            auto=True,  # MCP context = no interactive prompts
            archive=archive,
        )
        success = workflow.run()

    return mcp_response(
        {
            "status": "success" if success else "failure",
            "week_completed": week_completed,
            "week_next": week_next,
            "provider": provider,
            "dry_run": dry_run,
            "archive": archive,
            "message": (
                f"End-of-week workflow {'completed' if success else 'failed'} "
                f"for transition {week_completed} → {week_next}"
            ),
        }
    )
