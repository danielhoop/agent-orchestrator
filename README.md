# Agent task orchestrator

Plan a project with the Communicator, create a task queue, and start the coding and review workflow when you are ready.

## Workflow

1. Install Python 3.11 or newer and the Codex CLI, then sign in to Codex.
2. From this repository, run `open_gui.bat` on Windows or `bash open_gui.sh` on Linux. Keep the terminal open while using the GUI. The browser opens the **Projects** overview. Select a remembered project or enter the path to an existing project directory.
3. Discuss the project goals, scope, constraints, and acceptance criteria with the **Communicator** in the main chat. Ask it to inspect the project and propose a sequence of independently verifiable tasks.
4. Once the plan looks right, explicitly ask the Communicator to **create the tasks**. For example, “Create the agreed tasks, including their direct dependencies.” The GUI confirms the saved task files and their IDs. Open **Tasks** to inspect the queue and task details.
5. Review the settings in the project menu (the three-dot button). Use **Agent intelligence…** for models and reasoning effort, **Workflow mode…** for the checks to run, and **Config…** for execution, paths, and session settings.
6. Start the process yourself with **Actions → Resume work**, or enter `/resume` in chat. The orchestrator selects the next eligible task and reports progress in the chat history. Use **Actions → Pause** or **Pause after task** to stop at the corresponding boundary.

The worker implements tasks, and the intelligent worker investigates and solves in-depth coding problems raised through `NEED_HELP`. They have the same project permissions and tool access, with separate model and reasoning settings so the intelligent worker can use a stronger model. The working reviewer checks and can fix changes, and the independent reviewer performs the final check when enabled. The coordinator handles workflow checkpoints. The Communicator is the human-facing chat and can also answer questions about saved task history.

To open the GUI and to get into the project overview (where you can start to work on a new project):

```powershell
python agent_orchestrator.py
```

To open a project directly, run `python agent_orchestrator.py --project "C:\path\to\project"` from this repository. The project directory must already exist.

Web startup creates missing default configuration and task directories under the project's `.agent_orch/`. New web projects use dependency scheduling. Existing configuration and task locations are respected. Use `--no-browser` to print the local address without opening a browser, or `--port 0` to select an available port. Stop the server with Ctrl+C.

### Screenshots

#### Main chat history

![Main chat history](doc/img/gui-main-chat.png)

#### Tasks

![Tasks dialog](doc/img/gui-tasks.png)

#### Agent intelligence

![Agent intelligence dialog](doc/img/gui-agent-intelligence.png)

#### Configuration

![Config dialog](doc/img/gui-config.png)

## Setup

Install Python 3.11 or newer and the Codex CLI, and sign in to Codex. For a project without the web setup, copy the example `agent_orch_config.json` into the project's `.agent_orch/` directory and create its `agent_orch_tasks/` folder. The project directory is where the agents work.

## Plan and scan tasks

Before starting the orchestrator, ask a planning agent to examine the project, agree on the scope, and break the work into ordered, reviewable tasks. Have it save one Markdown file per task in the configured `task_dir`, using the filename convention `number-task_name.md`, for example:

```text
tasks/
  001-prepare-database.md
  002-add-project-api.md
  003-build-project-screen.md
```

Use unique numbers in the intended initial order. IDs can also have a letter prefix, such as `a026-add-logging.md`. Each task should state the goal, required work, acceptance criteria, relevant project files or documents, and any prerequisites so that a worker and reviewers can act on it independently. Review the plan before letting agents implement it.

Set `project_dir` and `task_dir` in the project's `.agent_orch/agent_orch_config.json`, then scan the task directory from this orchestrator directory:

```powershell
python agent_orchestrator.py --project-dir C:\path\to\project --status
```

The scan displays discovered tasks and records their filenames, statuses, and initial sort keys in `tasks.json` under the configured history directory. Check that the list and statuses match the plan. Initially, tasks are ordered by filename prefix; the saved `sort_key` can be adjusted independently afterwards. The scan does not start agents. Run it again after adding task files to refresh the list. Existing completion information is taken from the saved history and completion record; a scan alone does not establish that an existing implementation is complete.

To record partially completed work, set a task's `status` to `partial` in `tasks.json` and add a nonempty `remaining` string describing the work still needed. A partial task is eligible for selection in sort order, and its description is provided to the worker. Existing active or completed per-task state takes precedence; inspect that history before changing its status. A partial status takes precedence over the completion record until the task finishes.

Once the list is correct, start with `python agent_orchestrator.py run --project-dir C:\path\to\project --max-tasks 1`, or resume a task shown as running or stopped with `python agent_orchestrator.py resume 026 --project-dir C:\path\to\project` (using its ID).

## Commands

```powershell
python agent_orchestrator.py --project-dir C:\path\to\project --status
python agent_orchestrator.py run --project-dir C:\path\to\project --max-tasks 1
python agent_orchestrator.py resume 026 --project-dir C:\path\to\project
```

The browser interface opens to a project overview unless `--project-dir` is supplied, in which case it opens that project directly. Select a remembered project or enter another project directory. Projects are remembered as you open them in the browser; the list is stored locally in the orchestrator’s gitignored `.orchestrator-history/projects.json`. Projects used before this feature need to be opened once to appear. Use the bin icon to remove a project from the overview; its files and history stay in place. Choose Projects from the three-dot menu to return to the overview. Keep one browser tab per orchestrator instance: the selected project is shared by its tabs.

The browser interface is the default. Use `cli` for the interactive shell (`console` is an alias). Use `--status` to scan and display the task list, `run` to process the queue, and `resume TASK` to recover a specific task. `--max-tasks 1` limits a run to one completed task. Recover a running or stopped task before continuing the queue.

| Argument | Meaning |
| --- | --- |
| `--config PATH` | Select a configuration file. Defaults to the agent_orch_config.json file in the orchestrator root. |
| `--orchestrator-root PATH` | Directory for orchestrator files. Defaults to `.agent_orch` under the project root. Relative paths resolve against the project root. |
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

In dependency mode, add a `depends` array of direct prerequisite IDs to each task in `tasks.json`. For example, `"depends": ["026", "027"]` on task `025` means both tasks must finish before `025` can run by default. A missing or empty array means there are no prerequisites. The runner rejects unknown IDs, duplicates, and cycles. It uses the saved sort order to choose among ready tasks. Combine `--allow-partial-dependencies` with `--skip-partial` to run unstarted tasks whose prerequisites are finished or partial. The partial tasks retain their status and remaining-work notes. Set `"schedule": "dependencies"` in the project config to apply dependency mode to runs and explicit resumes.

The path options also accept underscore spellings, for example `--project_dir`. Paths in the config or on the command line can be absolute. A relative `project_dir` is resolved from the current terminal directory; relative task, history, completion, and prompt paths are resolved from the orchestrator root. If omitted, `project_dir` is the current directory, `task_dir` is `orchestrator_root/agent_orch_tasks`, and `orch_history_dir` is `orchestrator_root/.agent_orch_history`. The supplied file is a template; set task_dir when your tasks are elsewhere.

When running or scanning the queue, the runner saves resolved paths in the selected config unless `portable_config` is true. With portable configuration, command-line path overrides apply to the current invocation only. Specify the project directory or pass the config file with `--config` to select the setup.

## Configuration

The orchestrator reads `agent_orchestrator_global_config.json` beside its own script for global defaults. A project setting takes precedence. If either setting is absent, the independent reviewer defaults to `workspace-write`, which permits test fixtures and also permits project writes. Its review instructions still prohibit modifying implementation files. Set `independent_reviewer_sandbox` to `read-only` for stricter filesystem isolation. The coordinator uses `workspace-write` so its MCP tools can update tasks and history; its instructions prohibit editing implementation files, but the sandbox permits writes in the project workspace and the configured task and history directories. Existing sessions receive the selected sandbox setting when resumed.

Open **Config…** in the three-dot menu to edit project execution, review limits, session, path, and tool settings. Automatic commit, tasks-per-session, Codex Git-check, and temporary elevation settings can change during active work. Automatic commit changes take effect immediately, including for the current task. For a task without a clean start, the runner can record a clean working-tree checkpoint when automatic commits are enabled or the task resumes. Wait for chat to finish and pause active work before saving other settings, then restart the orchestrator to apply them. Path changes do not move existing data. Agent intelligence, workflow mode, and instructions have their own menu entries. Some changes to an unfinished task’s configuration require restoring its original settings before it can resume.

Use the supplied `agent_orch_config.json` as a starting point. Its fields are:

| Field | Purpose |
| --- | --- |
| `project_dir`, `task_dir`, `orch_history_dir`, `completed_file` | Working directory, task files, saved history, and completion record. |
| `tool_commands` | Optional mapping from tool names to executable and fixed arguments. Workflow agents receive these commands. Use paths relative to `project_dir`, absolute paths, or executable names on `PATH`. Changes apply when you resume a task. |
| `tool_commands_by_platform` | Optional per-platform tool command overrides keyed by `windows`, `wsl`, `linux`, or `macos`; the current Python environment determines the platform. |
| `portable_config` | When true, leave the project config file unchanged when running, keeping relative paths and per-platform settings portable. CLI path overrides apply only to that invocation. |
| `review_python` | Compatibility setting for reviewer Python when `tool_commands.python` is absent. |
| `independent_reviewer_enabled` | Optional boolean, default `true`. Set to `false` to use the working reviewer for the final review and required tests. |
| `independent_reviewer_sandbox` | `workspace-write` (default) or `read-only`. Project configuration overrides the orchestrator's global setting. Changes apply on resume. |
| `schedule` | `fixed` (default) follows saved queue order. `dependencies` selects tasks whose direct prerequisites are finished. |
| `roles` | Model and `reasoning_effort` for `worker`, `intelligent_worker`, `working_reviewer`, `independent_reviewer`, `coordinator`, and optionally `communicator`. The intelligent worker inherits the worker settings when omitted. The Communicator inherits the Coordinator settings when omitted. |
| `workflow_mode` | `rigorous` (default), `review_only`, `tests_only`, or `implement_only`. |
| `initial_rework_by` | `worker` or `working_reviewer`: who addresses the working reviewer's initial findings. |
| `max_worker_loops` | Limit for unfinished-implementation continuations and reviewer correction cycles. |
| `max_worker_handoffs` | Maximum ordinary working-review handoffs to the worker before the reviewer fixes remaining findings. Defaults to `max_worker_loops`. |
| `max_reviewer_loops` | Maximum correction cycles after independent review. |
| `tasks_per_session` | Number of completed tasks before role sessions rotate when task groups are not configured. |
| `task_group_sessions` | Optional groups such as `[["026", "027"], ["028"]]`; tasks in each group share role sessions. Every unfinished task must be assigned when groups are used. |
| `auto_commit` | `false` by default. When true, the runner requires a clean working tree before a new task, commits changes when the selected mode finishes and notes any pending review or tests in the commit message. The completion record is written only after all required checks pass. |
| `auto_decide` | `false` by default. When enabled, `DECISION_REQUIRED` goes to the decision maker, which can directly create tasks, change dependencies, and mark tasks obsolete. Required prerequisites run before the requesting role resumes. When disabled, `DECISION_REQUIRED` pauses the workflow for user intervention. Configure it under **Workflow mode…**. |

Task IDs in groups use the filename prefix, without an added `T`. The coordinator keeps a separate session for the task directory. If that session fails, the runner records the failure and tries one replacement.

### Agent instructions

Open the project menu (three dots) → **Agent instructions…** to edit guidance for workflow phases and chat roles. The editor saves to agent_orch_prompts.json in the orchestrator root by default. Set "agent_prompts_file" in your project configuration to use a different JSON file, relative to orchestrator_root or absolute. In the file, "phases" maps workflow phases to instruction strings. Decision maker prompts include make_decision (specification decisions and task changes) and make_decision_upgrade (approve or decline UPGRADE requests). During make_decision, the decision maker can create tasks, set dependencies, and mark tasks obsolete. The intelligent worker’s `intelligent_work` prompt handles `NEED_HELP` requests. Existing `make_decision_help` overrides are carried forward as `intelligent_work`. "chat" maps worker, intelligent_worker, working_reviewer, independent_reviewer, coordinator, communicator, and decision_maker to instructions for chat. Omit entries to use built-in defaults. Changes take effect on the next phase or chat turn. These are editable guidance, not the entire assembled request. The editor previews the standard assembled request, including placeholders for task-specific context. Project requirements still govern required verification, and the runner keeps its response formats and decision rules. Before a working review, the reviewer can return a worker’s explicitly unfinished implementation to the worker without starting review or tests; the existing review cycle limit still applies.

In the web interface, choose the project menu → **Reset roles…**, select one or more roles, and confirm with **OK**. Each selected role starts a fresh session on its next call. The reset keeps the transcript, task progress, and review records. Recover interrupted calls before resetting their role.

Choose **History…** from the three-dot menu to browse each task’s recorded agent requests and responses in order. Filter by one or more roles and search task names or communication text.

Sort tasks by their latest saved workflow attempt or by task number. Tasks without activity appear after tasks with recorded activity in date order.

## How work moves through the team

The runner selects an unfinished task using the `sort_key` saved in `tasks.json`. Initially keys follow filename order; you can edit them to change the order without renaming tasks. The worker implements the task, the working reviewer checks it, and the independent reviewer checks the result. Reviews can send work back for correction. The runner stops when it cannot proceed safely or needs your input.

When an agent needs a decision and auto-decide is enabled, the decision maker resolves it and can directly adapt task contents and queue metadata. The coordinator handles workflow checkpoints such as `BLOCKED`, where it can direct the worker or reviewer, stop, resume another existing task, or update the queue. Review-cycle limits stop automatically without a coordinator call. A switched-away task remains stopped for review after the selected task finishes. Nested switches stop for inspection.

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

Install the required dependencies into the configured environments before launching the agents. The agent uses the matching command prefix when it needs that tool. With `tool_commands_by_platform`, matching entries override the common commands. Run the orchestrator using Python and Codex installed in the desired environment; this selects commands for that environment and does not launch WSL from Windows. Windows and WSL use separate task and session histories because their absolute paths differ; do not run them concurrently against the same checkout.

The completion record defaults to `task_dir/_completed.md`, containing one completed task filename per line. Set `completed_file` in the project config or pass `--completed-file PATH` to select another location; relative overrides resolve against `project_dir`. The resolved path is saved in the selected config and reused on later scans and resumes. After independent approval the runner records completion even when `auto_commit` is false. A configured `.json` path uses a structured JSON record instead; the task directory's `_completed.md` is also read for compatibility. Existing explicitly configured paths are preserved.

## Details

### Sessions and reviews

Each role starts a session on its first call and resumes it on subsequent calls. Sessions are scoped to the task directory; the independent reviewer uses its configured sandbox. Without task groups, role sessions rotate after `tasks_per_session` completed tasks. With `task_group_sessions`, each group has its own sessions, which do not rotate at that interval. Changing group membership creates a new set of sessions. Groups select sessions, not execution order. Task IDs are case-insensitive, leading zeroes are ignored, and each ID may occur only once in the groups.

The decision maker has a separate session for each task, reused for all decisions on that task. Its model and reasoning settings default to the coordinator's and can be configured under **Agent intelligence…**. Decision calls and results are retained in task history. During a decision it can use queue tools to create tasks, set dependencies, and mark tasks obsolete. The coordinator retains queue tools for workflow checkpoints. If a prerequisite or decision cannot be completed, the workflow retains its checkpoint for recovery.

Prerequisites run under the selected workflow mode. If automatic commits are enabled and the current task began from a recorded clean working tree, the orchestrator first commits its unfinished changes as a clearly labelled checkpoint. It then commits each prerequisite separately and commits the original task when it finishes. Implement and test cannot start a new implementation task.

In **Workflow mode…**, select “Reviewer fixes directly” to have the working reviewer address findings. Otherwise, set the maximum number of review handoffs to the worker; after that, the working reviewer fixes remaining findings. A worker’s explicitly unfinished implementation may still be returned to the worker before review, subject to `max_worker_loops`. `max_worker_loops` also limits additional reviewer correction cycles; `max_reviewer_loops` limits cycles after independent review. Each agent must return a status and explanation. A malformed response gets one formatting retry in the same session.

### Coordination and task order

The coordinator and decision maker use a local Model Context Protocol (MCP) server over standard input and output for queue changes. The coordinator can insert or reorder tasks, set dependencies, mark tasks obsolete, and record workflow decisions. During decision phases, the decision maker can insert tasks, set dependencies, and mark tasks obsolete. Insertions create a task file and place it before a specified task without renaming existing files. Inserted tasks get individual role sessions when explicit groups are configured.

The `reorder_task` tool accepts `request_id`, `task`, `before_task`, and `reason`. Both task IDs must be queued (`not_started` or `partial`). It moves the first task immediately before the second in the queue and saves the new order in `tasks.json`. A journal records the reason and prevents a retry of a completed request from undoing later changes. In dependency mode, the new order breaks ties among ready tasks.

The coordinator or decision maker can call `set_dependencies` with `task`, `depends`, and `reason` to replace an unfinished task’s direct prerequisites. Send an empty array to clear them. The tool validates the graph before saving. Only the coordinator uses `decide` to resolve workflow checkpoints.

The runner applies the recorded MCP decision. Workers and reviewers report their status and findings in their Codex CLI responses.

An agent can request a decision; a `BLOCKED` response can trigger a coordinator checkpoint. Review-cycle limits stop directly in the orchestrator. One continuation is allowed per task before a further coordinator checkpoint stops for user input. The coordinator can resume another task, leaving the original stopped for review. Pending switches survive restarts; circular or nested switches stop for inspection.

### Temporary full access for workflow roles

If a worker, intelligent worker, working reviewer, or independent reviewer command fails because it needs access beyond the role's normal sandbox, that role can return `UPGRADE` with the exact operation, command, failure, and reason full access is needed. The decision maker chooses `UPGRADE_APPROVED` or `UPGRADE_DECLINED`. Approval resumes the requesting role once with Codex `--yolo`; it should perform only the approved operation and return `DOWNGRADE` when done. The orchestrator then resumes that role with its normal sandbox. A decline must explain why and give a concrete alternative; the role tries that approach without elevated access and reports `BLOCKED` if it cannot proceed.

Temporary full-access escalation is disabled by default. If a role requests `UPGRADE` while it is disabled, the orchestrator declines automatically and stops the task. Enable **Allow temporary full-access escalation** in **Config… → Execution**, then run `/resume` to continue.

The runner preserves `sort_key` values across scans and uses task IDs to break ties. Initial keys are spaced by 1000. Duplicate task IDs are rejected.

### History and recovery

History is separated by an MD5 hash of the task-directory path relative to the orchestrator root beneath `orch_history_dir`. Changing the history directory starts a separate history and session registry. The repository's `.orchestrator-history` is ignored by Git; configure exclusions if needed for another location. `tasks.json` maps task IDs to filenames and records statuses such as `not_started`, `running`, `finished`, and `stopped`.

Only one runner can hold the lock for a task directory. Attempts record child process IDs, and recovery refuses to resume while the old process may still be alive; it does not kill unknown processes. A completed recorded attempt is applied without another agent call. An interrupted attempt with a saved session is resumed with an instruction to inspect existing work. If no matching session was captured, inspect the history manually. Resuming a stopped task retries its stopped phase and resets its review cycle counts.

When `auto_commit` is enabled, avoid concurrent edits. The runner records the selected mode and pending verification in each commit, including an empty commit when there are no file changes, and uses task and outcome markers to avoid repeating a commit during recovery.

### Verification

Run `python tests/verify_orchestrator_tools.py` for isolated coordinator insertion and decision checks. Add `--live` to exercise the tools through an actual Codex session using temporary tasks.

### Local browser chat

To set up a new project, run the command below against an existing project directory. Web startup creates a missing configuration and task directory under `.agent_orch/`. It uses dependency scheduling for new configs and respects existing configuration files and task locations.

~~~powershell
python ..\agent-orchestrator\agent_orchestrator.py web --project "C:\path\to\project"
~~~

With the workflow paused, ask the Communicator to create a batch of tasks from your requirements. It can read [README_AGENT.md](README_AGENT.md) for the format and use the project task queue to save Markdown files and direct dependencies. An agent setting up tasks from a shell can follow the same guide.

From the project directory, start `python ../agent-orchestrator/agent_orchestrator.py web --project .` (use `--orchestrator-root` to select a custom location). The server opens the local address in your default browser when possible, normally `http://127.0.0.1:8765/`. If it cannot open a browser, open the printed address manually. Use `--no-browser` to skip automatic opening. Use `--port 0` to choose an available port. Stop the server with Ctrl+C.

Ordinary web chat goes to the **Communicator**, including while the workflow runs. When you ask it to make project changes, it can edit task descriptions or other project files and verify the requested work itself. If you also ask it to inform a workflow role, it should make the changes before staging the handoff; a handoff alone does not resume work. Its own session keeps conversation and handoff drafts out of the coordinator's workflow context. Ask it for task status, review findings, recorded decisions, or what another role reported. It can read the project's saved workflow records and cite the task and attempt. To act on a draft, say, “Forward this handoff to the worker and resume the work with the latest task.” The Communicator stages the request and the web workflow validates it after the response. When no task is specified for resume, it selects the running task, the most recently updated stopped task, or the next eligible task in that order. A combined request queues the handoff for that task and starts the recipient through the normal workflow. Recover an interrupted call before switching roles.

Open **Tasks** to browse status, read review findings, and edit task Markdown or current workflow feedback. Open **Actions** for resume, pause, catchup, and status. The project menu contains **Agent instructions…** and **Reset roles…**. The Communicator is available in the instructions editor and reset dialog. Double-click a command example to insert a template and press Tab to move between fields. Use `/resume` to recover the saved phase, `/resume @reviewer #008` to select a role and task, and `/message @worker text` to send guidance directly to a workflow role. Progress and handoff results appear in chat. Enter sends a message and Shift+Enter adds a line.

The project menu’s **Agent intelligence…** changes each role's model and reasoning effort in the selected project config. A short ephemeral Codex call checks each changed model and effort combination. The editor saves the changes together after all checks pass and reports the role and error if a check fails. New agent calls use the saved settings.

The project menu’s **Workflow mode…** selects what to do on the next task or resume. Rigorous implements, reviews, and tests. Implement and review implements and reviews the code without running tests. Implement and test runs required tests on previously implemented tasks. Implementation only stops each task after implementation. The runner tracks pending review and tests independently, and moves a task to the completion record once both checks pass. Implement and review and Implementation only let dependent implementation proceed while verification is pending. Rigorous still requires complete prerequisites. Recover interrupted calls using the mode in which they started. Use the **Enable independent reviewer** checkbox to control the separate reviewer. With it disabled, the working reviewer handles the checks required by the selected mode.

In the chat composer, choose a recipient to queue guidance for that role. The pause button schedules a pause after the selected role finishes, including any queued guidance; selecting another role and pressing pause replaces the previous target. The interrupt button stops the currently active role when its agent call can be recovered, regardless of the selected recipient. A scheduled pause waits until its role runs, so choose a role included in the current workflow.

The Communicator runs with workspace-write access. If its MCP tools are unavailable, it can invoke the local workflow bridge through the shell. The bridge stages explicitly requested handoffs and task plans for the orchestrator to validate and apply.

The transcript and chat call logs persist under `web-chat/` in the configured history directory, separated by task-directory hash. Role session registries are stored under the configured orchestrator history directory. Chat renders Markdown with the bundled MIT-licensed markdown-it 15.0.3, with raw HTML and Markdown image loads disabled. The server listens on loopback and holds the normal runner lock for the task directory.

Use /catchup to process checks for tasks that were already implemented when the command started. The selected workflow mode determines whether to review, test, or both. /catchup #028 limits the snapshot through task 028 in queue order. Catchup stops at a blocker and does not continue into new implementation tasks.

While the Communicator responds, press Enter to queue another message for after the current response. The square stop icon interrupts the active chat turn; already queued messages continue afterward. If the app restarts with queued messages, use **Resume queued** after the previous process has exited. To guide the coordinator during a workflow call, select **Coordinator** as the recipient and send the guidance. Use the interrupt role button to interrupt the active call. Resume the task to recover the interrupted call and deliver queued guidance. Interrupting a call does not undo actions it has already performed.

### Interactive console

When running in a terminal, enter commands while an agent is working. Redirected or noninteractive stdin is never read. Agent calls cannot receive new stdin after they start: guidance is saved and delivered in a follow-up call in the same role session before the workflow advances. Guidance for another role waits until that role runs.

- `/chat @role` opens a conversation in the role’s workflow session, creating it if necessary so later workflow calls can reuse it. Enter ordinary messages, then use `/endchat` (or `/exit`) to return to the console. Chat does not start or advance tasks. With task session groups, use `/chat @role #TASK` to select the group; without a task, a unique active task or the next eligible task selects it. `/chat @role isolated` starts a fresh isolated session that the workflow does not reuse. Calls run one at a time and use the configured role sandbox.
- In a POSIX terminal supporting the Kitty keyboard protocol, chat uses Enter to send and Shift+Enter to add a line. If enhanced keyboard support is unavailable, the regular line-based interface remains available. In chat, multiline pastes are submitted as one message when the terminal supports bracketed paste. Otherwise enter `/multiline`, paste or type the text, then enter `/send` on its own line; `/cancel` discards the draft. Lines such as `/quit` in the draft are treated as text.
- `/message text` sends guidance to the active role. `/message @reviewer text` and `/message@reviewer text` target a role explicitly. Recipients are `@worker`, `@intelligent_worker`, `@reviewer` (or `@working_reviewer`), `@independent_reviewer`, and `@coordinator` (or `@orchestrator`).
- `/start @ROLE [#TASK] [text]` (also `/resume`) starts or resumes that role, optionally with guidance. For example, `/start @coordinator #027 Continue with the reviewer` selects task 027; `/start @coordinator Resume where the last task stopped` chooses the task automatically and sends the full sentence as guidance. Unprefixed IDs such as `027` or `T027` remain supported. A first word shaped like a task ID is interpreted as one; use `/message` first if the guidance must begin with such a word.
- `/messages` or `/messagequeue` lists IDs, recipients, text, and delivery status. `/edit ID replacement text` and `/delete ID` work only while a message is queued.
- `/help` lists the available commands. `/status` shows the current task and role. `/pause` (alias `/stop`) lets the current call and its queued guidance finish, saves the handoff, and stops before the next phase. `/pause after task` continues all phases required by the selected workflow mode and stops before starting the next task; if a task is blocked, the request remains pending when it is resumed. Resume with `resume TASK_NUMBER`.

Messages, edits, deletions, and delivery records are kept in the history directory's `console.json`. An interrupted delivery is recovered on resume; inspect the task history if the runner reports that a session cannot be recovered. Coordinator follow-ups must record a fresh MCP decision, which Python applies.


### Console mode

Run `python agent_orchestrator.py cli` (with the usual configuration options) to open the orchestrator without starting a task. The console stays open after work pauses or finishes. For example:

```text
/message reviewer Clean up task 026 and hand it to the independent reviewer.
/start reviewer 026
```

`/message reviewer text` also accepts the `@reviewer` and `/message@reviewer` forms. `/start @ROLE [#TASK] [text]` and `/resume @ROLE [#TASK] [text]` both start the selected role, resuming its saved Codex session when available. If #TASK is omitted, the console selects the single running or stopped task, or the first queued task. Specify the task number if several tasks need attention. A role selection can move an idle task to that workflow phase; it is recorded in the task history. An interrupted call must be recovered in its existing role before switching roles.

The console prefers the ID from the task filename. If there is no exact match and only one task has that number, the console can add or remove a letter prefix. If several tasks share the number, enter the desired ID explicitly.

While the console is idle, `/message text` queues guidance for the next agent. `/resume` and `/resume next` resume the saved workflow or start the next eligible queued task if there is nothing to recover. Stopped work still needs to pass review before the queue advances.

Guidance queued before a role starts is included in its first call. After the selected task completes, the runner continues with the normal task queue. Use `/pause` to finish the current call and return to the console; `/resume ROLE [TASK]` continues from there. `/quit` exits when idle. If a task stops at a review cycle limit, use `/resetlimit` for the only stopped task or `/resetlimit TASK` to select one, then resume it. Use `/resetlimit latest` or `/resetlimit recent` to select the task with the latest recorded activity. That task must be stopped before its limits can be reset. This restores the task's review and coordinator retry budgets and preserves its saved phase and findings. The coordinator continues to apply its recorded tool decisions, and ordinary noninteractive execution is unchanged.
