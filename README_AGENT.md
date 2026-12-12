# Set up tasks for Agent Orchestrator

Read the target project's instructions before planning. Agree on the scope with the user, then break the work into tasks small enough to implement and verify independently.

## Prepare the project

The default orchestrator root is **.agent_orch/** in the project. It contains **agent_orch_tasks/**, **agent_orch_config.json**, **agent_orch_prompts.json**, and **.agent_orch_history/**. An existing project config can set different locations.

To initialize the defaults, open the web interface from a sibling checkout. Use python3 in WSL.

~~~powershell
python ..\agent-orchestrator\agent_orchestrator.py web --project "C:\path\to\project"
~~~

The project directory must already exist. Web startup creates a missing default config and task folder. To prepare the project without the web interface, copy the example config from the orchestrator root into the project if the project has no config and create the default agent_orch_tasks/ folder under .agent_orch/. Set schedule to "dependencies" when preparing a new queue. Use the task and history paths from the selected config for existing projects.

## Write each task

Use one UTF-8 Markdown file per task. New tasks use a unique, zero-padded number and a short kebab-case title, such as **001-create-job-repository.md**. Keep an assigned ID stable. Use bare IDs such as **001** when recording dependencies. The runner also accepts existing letter-prefixed IDs such as **a026**. Keep plans, indexes, evidence, and the completion record out of the numbered filename pattern.

~~~markdown
# 001 — Create the job repository

## Goal
Store and retrieve jobs by project.

## Scope
Implement the repository and its schema migration. Use the existing database layer.

## Acceptance criteria
- Jobs round-trip with their status and timestamps.
- Looking up a job from another project returns no result.
- Run the focused repository and migration tests.

## References
- docs/storage.md
~~~

Explain any project conventions, meaningful constraints, and manual verification that the worker or reviewer needs. Point to real files and commands when available. Leave the completion record to the workflow.

## Record dependencies

In dependency scheduling, the live **tasks.json** inventory is the source of truth. A numbered Markdown task can explain a prerequisite to readers, and the scheduler reads the corresponding direct prerequisite IDs from the inventory's **depends** array. Use only direct prerequisites. Unknown IDs, duplicates, and cycles are invalid.

- **In Communicator chat**, call **workflow_guide.task_setup_guide** for this guide and **workflow_guide.task_status** for existing tasks. Use **workflow_guide.create_tasks** once the user asks to save the plan. Submit a tasks array with a unique local **key** made of lowercase words such as **job-repository**, a one-line **title**, Markdown **instructions**, and an optional **depends_on** array. Dependencies can reference keys in the same batch or existing task IDs. The runner assigns numbers, creates the task files, and records their dependencies in the live inventory. Wait for the web UI's save confirmation before reporting task IDs as final.
- **In a shell**, write the numbered files, then run **--status** with the same project or config to generate the inventory. The completion record and current statuses come from the existing workflow. Update only the new task entries' **depends** fields in **tasks.json** under the configured history directory and task-directory hash. Match the inventory by its **task_dir** field, relative to the orchestrator root. Run **--status --schedule dependencies** to validate the graph without starting agents.

For example, if **002** needs **001**, update the existing entry for **002** as shown below and preserve its other fields.

~~~json
{"id": "002", "file": "002-add-job-handler.md", "depends": ["001"]}
~~~

With fixed scheduling, order comes from the queue's sort keys. Select dependency scheduling to enforce prerequisites.

Finish by reporting the task IDs, their direct dependencies, and any assumptions the user needs to review.
