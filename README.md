# Agent task orchestrator

Run a sequence of coding tasks with Codex. A worker implements each task, a working reviewer checks and can help fix it, and an independent reviewer makes the final check. A coordinator helps resolve issues and can add tasks to the queue.

## Setup

Install Python 3.11 or newer and the Codex CLI, and sign in to Codex. Copy `agent_orchestrator_config.json` from this directory into the project directory, then edit the copy for your project. The project directory is where the agents work.

## Plan and scan tasks

Before starting the orchestrator, ask a planning agent to examine the project, agree on the scope, and break the work into ordered, reviewable tasks. Have it save one Markdown file per task in the configured `task_dir`, using the filename convention `number-task_name.md`, for example:

```text
tasks/
  001-prepare-database.md
  002-add-project-api.md
  003-build-project-screen.md
```

Use unique numbers in the intended initial order. IDs can also have a letter prefix, such as `a026-add-logging.md`. Each task should state the goal, required work, acceptance criteria, relevant project files or documents, and any prerequisites so that a worker and reviewers can act on it independently. Review the plan before letting agents implement it.

Set `project_dir` and `task_dir` in the project?s `agent_orchestrator_config.json`, then scan the task directory from this orchestrator directory:

```powershell
python agent_orchestrator.py --project-dir C:\path\to\project --status
```

The scan displays discovered tasks and records their filenames, statuses, and initial sort keys in `tasks.json` under the configured history directory. Check that the list and statuses match the plan. Initially, tasks are ordered by filename prefix; the saved `sort_key` can be adjusted independently afterwards. The scan does not start agents. Run it again after adding task files to refresh the list. Existing completion information is taken from the saved history and completion record; a scan alone does not establish that an existing implementation is complete.

To record partially completed work, set a task's `status` to `partial` in `tasks.json` and add a nonempty `remaining` string describing the work still needed. A partial task is eligible for selection in sort order, and its description is provided to the worker. Existing active or completed per-task state takes precedence; inspect that history before changing its status. A partial status takes precedence over the completion record until the task finishes.

Once the list is correct, start with `python agent_orchestrator.py --project-dir C:\path\to\project --max-tasks 1`, or resume a task shown as running or stopped with `python agent_orchestrator.py resume 026 --project-dir C:\path\to\project` (using its ID).

## Commands

```powershell
python agent_orchestrator.py --project-dir C:\path\to\project --status
python agent_orchestrator.py --project-dir C:\path\to\project --max-tasks 1
python agent_orchestrator.py resume 026 --project-dir C:\path\to\project
```

The first command scans and displays the task list without starting agents. The second runs at most one task; omit `--max-tasks` to continue through remaining tasks. The third resumes task 026. An existing running or stopped task may need to be resumed before other work can continue.

| Argument | Meaning |
| --- | --- |
| `--config PATH` | Select a configuration file. Default: `agent_orchestrator_config.json` in `project_dir` (or the current directory when no project is specified). |
| `--project-dir PATH` | Override the project working directory. |
| `--task-dir PATH` | Override the task directory. |
| `--orch-history-dir PATH` | Override the history directory. |
| `--codex PATH` | Select the Codex executable. Default: `codex` on PATH. |
| `--completed-file PATH` | Override the completion record path. |
| `--max-tasks N` | Stop after N completed tasks. |
| `--skip-partial` | Continue from the first `not_started` task in saved queue order and skip `partial` tasks for this run. Combine with `--max-tasks 1` to run only that task. |
| `--allow-partial-dependencies` | In dependency mode, let tasks marked `partial` satisfy prerequisites for this run. |
| `--schedule fixed\|dependencies` | Override the configured scheduling mode for this invocation. |
| `--status` | Scan and display the inventory without running agents. |
| `resume ID` | Resume a particular interrupted or stopped task. |

`--skip-partial` leaves partial tasks and their `remaining` notes in the inventory. Running or stopped tasks still follow the usual recovery rules. If a coordinator switch targets a partial task, the runner keeps the switch pending and asks you to rerun without `--skip-partial`.

In dependency mode, add a `depends` array of direct prerequisite IDs to each task in `tasks.json`. For example, `"depends": ["026", "027"]` on task `025` means both tasks must finish before `025` can run by default. A missing or empty array means there are no prerequisites. The runner rejects unknown IDs, duplicates, and cycles. It uses the saved sort order to choose among ready tasks. Combine `--allow-partial-dependencies` with `--skip-partial` to run unstarted tasks whose prerequisites are finished or partial. The partial tasks retain their status and remaining-work notes. Set `"schedule": "dependencies"` in the migration's config to apply dependency mode to runs and explicit resumes.

The path options also accept underscore spellings, for example `--project_dir`. Paths in the config or on the command line can be absolute. A relative `project_dir` is resolved from the current terminal directory; relative task and history directories are resolved from the project directory. If omitted, `project_dir` is the current directory, `task_dir` is `project_dir/tasks`, and `orch_history_dir` is `project_dir/.orchestrator-history`. The supplied file is a template; set task_dir when your tasks are elsewhere.

The runner saves the resolved project, task, history, and completion-file paths in the selected config file. To return to the setup, specify its project directory or pass its config file with `--config`. Command-line path overrides take precedence and are saved to that config file.

## Configuration

Use the supplied `agent_orchestrator_config.json` as a starting point. Its fields are:

| Field | Purpose |
| --- | --- |
| `project_dir`, `task_dir`, `orch_history_dir`, `completed_file` | Working directory, task files, saved history, and completion record. |
| `tool_commands` | Optional mapping from tool names to executable and fixed arguments. Every agent role receives these commands. Use paths relative to `project_dir`, absolute paths, or executable names on `PATH`. Changes apply when you resume a task. |
| `review_python` | Compatibility setting for reviewer Python when `tool_commands.python` is absent. |
| `schedule` | `fixed` (default) follows saved queue order. `dependencies` selects tasks whose direct prerequisites are finished. |
| `roles` | Model and `reasoning_effort` for `worker`, `working_reviewer`, `independent_reviewer`, and `coordinator`. |
| `initial_rework_by` | `worker` or `working_reviewer`: who addresses the working reviewer's initial findings. |
| `max_worker_loops` | Maximum correction cycles after the working review. |
| `max_reviewer_loops` | Maximum correction cycles after independent review. |
| `tasks_per_session` | Number of completed tasks before role sessions rotate when task groups are not configured. |
| `task_group_sessions` | Optional groups such as `[["026", "027"], ["028"]]`; tasks in each group share role sessions. Every unfinished task must be assigned when groups are used. |
| `auto_commit` | `false` by default. When true, the runner requires a clean working tree before a new task, commits the completion record and changes after independent approval. |

Task IDs in groups use the filename prefix, without an added `T`. The coordinator keeps a separate session for the task directory. If that session fails, the runner records the failure and tries one replacement.

## How work moves through the team

The runner selects an unfinished task using the `sort_key` saved in `tasks.json`. Initially keys follow filename order; you can edit them to change the order without renaming tasks. The worker implements the task, the working reviewer checks it, and the independent reviewer checks the result. Reviews can send work back for correction. The runner stops when it cannot proceed safely or needs your input.

When an agent needs a decision or a review limit is reached, the coordinator examines the findings. It can direct the worker or reviewer, stop, resume another existing task, or insert a new task before an existing one. A switched-away task remains stopped for review after the selected task finishes. Nested switches stop for inspection.

Requests, responses, decisions, sessions, and task states are saved under the history directory. This lets you review what happened and resume work. Before resuming an interrupted agent call, the runner checks whether its process may still be running. If it cannot identify the session, inspect the saved history before proceeding.

For example, configure a Linux virtual environment and Java in the project's JSON config:

```json
{
  "tool_commands": {
    "python": ["./.venv-linux/bin/python", "-B"],
    "java": ["/opt/jdk/bin/java"]
  }
}
```

Install the required dependencies into the configured environments before launching the agents. The agent uses the matching command prefix when it needs that tool.

The completion record defaults to `task_dir/_completed.md`, containing one completed task filename per line. Set `completed_file` in the project config or pass `--completed-file PATH` to select another location; relative overrides resolve against `project_dir`. The resolved path is saved in the selected config and reused on later scans and resumes. After independent approval the runner records completion even when `auto_commit` is false. A configured `.json` path uses a structured JSON record instead; the task directory's `_completed.md` is also read for compatibility. Existing explicitly configured paths are preserved.

## Details

### Sessions and reviews

Each role starts a session on its first call and resumes it on subsequent calls. Sessions are scoped to the task directory; the independent reviewer runs in a read-only sandbox. Without task groups, role sessions rotate after `tasks_per_session` completed tasks. With `task_group_sessions`, each group has its own sessions, which do not rotate at that interval. Changing group membership creates a new set of sessions. Groups select sessions, not execution order. Task IDs are case-insensitive, leading zeroes are ignored, and each ID may occur only once in the groups.

The initial implementation and review do not count as correction cycles. `max_worker_loops` limits cycles after the working review, including corrections by the working reviewer when `initial_rework_by` is `working_reviewer`; `max_reviewer_loops` limits cycles after independent review. Each agent must return a status and explanation. A malformed response gets one formatting retry in the same session.

### Coordination and task order

The coordinator has read-only filesystem access and uses a local Model Context Protocol (MCP) server over standard input and output to insert tasks, reorder the queue, and record decisions. Insertions create a task file and place it before a specified task without renaming existing files. Inserted tasks get individual role sessions when explicit groups are configured.

The `reorder_task` tool accepts `request_id`, `task`, `before_task`, and `reason`. Both task IDs must be queued (`not_started` or `partial`). It moves the first task immediately before the second in the queue and saves the new order in `tasks.json`. A journal records the reason and prevents a retry of a completed request from undoing later changes. In dependency mode, the new order breaks ties among ready tasks.

The coordinator can call `set_dependencies` with `task`, `depends`, and `reason` to replace an unfinished task’s direct prerequisites, including its own. Send an empty array to clear them. The tool validates the graph before saving, and the coordinator still calls `decide` to resolve the checkpoint.

The runner applies the recorded MCP decision. Workers and reviewers report their status and findings in their Codex CLI responses.

An agent can request a decision; blocked responses and exhausted review limits also trigger a coordinator checkpoint. One continuation is allowed per task before a further checkpoint stops for user input. The coordinator can resume another task, leaving the original stopped for review. Pending switches survive restarts; circular or nested switches stop for inspection.

The runner preserves `sort_key` values across scans and uses task IDs to break ties. Initial keys are spaced by 1000. Duplicate task IDs are rejected.

### History and recovery

History is separated by task-directory hash beneath `orch_history_dir`. Changing the history directory starts a separate history and session registry. The repository's `.orchestrator-history` is ignored by Git; configure exclusions if needed for another location. `tasks.json` maps task IDs to filenames and records statuses such as `not_started`, `running`, `finished`, and `stopped`.

Only one runner can hold the lock for a task directory. Attempts record child process IDs, and recovery refuses to resume while the old process may still be alive; it does not kill unknown processes. A completed recorded attempt is applied without another agent call. An interrupted attempt with a saved session is resumed with an instruction to inspect existing work. If no matching session was captured, inspect the history manually. Resuming a stopped task retries its stopped phase and resets its review cycle counts.

When `auto_commit` is enabled, avoid concurrent edits. The runner uses a task marker in the commit to avoid repeating a completed commit during recovery.

### Verification

Run `python tests/verify_orchestrator_tools.py` for isolated coordinator insertion and decision checks. Add `--live` to exercise the tools through an actual Codex session using temporary tasks.

### Interactive console

When running in a terminal, enter commands while an agent is working. Redirected or noninteractive stdin is never read. Agent calls cannot receive new stdin after they start: guidance is saved and delivered in a follow-up call in the same role session before the workflow advances. Guidance for another role waits until that role runs.

- `/message text` sends guidance to the active role. `/message @reviewer text` and `/message@reviewer text` target a role explicitly. Recipients are `@worker`, `@reviewer` (or `@working_reviewer`), `@independent_reviewer`, and `@coordinator`.
- `/messages` or `/messagequeue` lists IDs, recipients, text, and delivery status. `/edit ID replacement text` and `/delete ID` work only while a message is queued.
- `/help` lists the available commands. `/status` shows the current task and role. `/pause` (alias `/stop`) lets the current call and its queued guidance finish, saves the handoff, and stops before the next phase. Resume with `resume TASK_NUMBER`.

Messages, edits, deletions, and delivery records are kept in the history directory's `console.json`. An interrupted delivery is recovered on resume; inspect the task history if the runner reports that a session cannot be recovered. Coordinator follow-ups must record a fresh MCP decision, which Python applies.


### Console mode

Run `python agent_orchestrator.py console` (with the usual configuration options) to open the orchestrator without starting a task. The console stays open after work pauses or finishes. For example:

```text
/message reviewer Clean up task 026 and hand it to the independent reviewer.
/start reviewer 026
```

`/message reviewer text` also accepts the `@reviewer` and `/message@reviewer` forms. `/start ROLE [TASK]` and `/resume ROLE [TASK]` both start the selected role, resuming its saved Codex session when available. If TASK is omitted, the console selects the single running or stopped task, or the first queued task. Specify the task number if several tasks need attention. A role selection can move an idle task to that workflow phase; it is recorded in the task history. An interrupted call must be recovered in its existing role before switching roles.

The console prefers the ID from the task filename. If there is no exact match and only one task has that number, the console can add or remove a letter prefix. If several tasks share the number, enter the desired ID explicitly.

While the console is idle, `/message text` queues guidance for the next agent. `/resume` and `/resume next` resume the saved workflow or start the next eligible queued task if there is nothing to recover. Stopped work still needs to pass review before the queue advances.

Guidance queued before a role starts is included in its first call. After the selected task completes, the runner continues with the normal task queue. Use `/pause` to finish the current call and return to the console; `/resume ROLE [TASK]` continues from there. `/quit` exits when idle. If a task stops at a review cycle limit, use `/resetlimit` for the only stopped task or `/resetlimit TASK` to select one, then resume it. This restores the task's review and coordinator retry budgets and preserves its saved phase and findings. The coordinator continues to apply its recorded tool decisions, and ordinary noninteractive execution is unchanged.
