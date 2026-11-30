# Task schema

This page lists every field of the task JSON. The
[task data format](task-data-format.md) describes how the dataset stores a
task in a row and how to read it.

## Conventions

- A task is a JSON object. Field names are in snake case.
- The type of a field is `string`, `integer`, `boolean`, `object`, or one of
  the object and enum types of this page. A type name such as
  `GoldTrajectory` labels a type in this reference and does not appear in the
  JSON.
- A field that repeats holds a JSON array of values of its type.
- An enum value is a string that holds the name of the value, for example
  `"GRIDWELL_MAIL"`.
- A field that a task does not set is absent from the JSON.

## Task

A task holds everything needed to run and score one sample: the user query,
the environment, the verification, and the gold trajectories.

| Field | Type | Repeats | Description |
| --- | --- | --- | --- |
| `user_simulation_metadata` | [`UserSimulationMetadata`](#usersimulationmetadata) | no | The user query and the information for simulating the user turns that follow it. |
| `environment_config` | [`EnvironmentConfiguration`](#environmentconfiguration) | no | The configuration of the tool-use environment. |
| `verification` | [`VerificationConfiguration`](#verificationconfiguration) | no | The checks that verify that the task is completed successfully. |
| `gold_trajectories` | [`GoldTrajectory`](#goldtrajectory) | yes | Gold trajectories that solve the task correctly. |
| `task_properties` | [`TaskProperties`](#taskproperties) | no | Properties that categorize the task. |
| `task_id` | `string` | no | Stable identifier of the task. A task keeps it in every data version. |
| `contamination_canary` | `string` | no | Canary marker of the task. It is host-only publication metadata and is kept out of agent, simulator, and verifier prompts, tool arguments, and environment setup. See [canary metadata](task-data-format.md#canary-metadata). |

## User simulation

### UserSimulationMetadata

The user query and the information for simulating the user turns that follow
it. The simulated turns cover tasks whose initial query is underspecified or
ambiguous. For example, after the query "Set a meeting with Jon for tomorrow"
the assistant asks for the time and the simulated user answers "10am".

| Field | Type | Repeats | Description |
| --- | --- | --- | --- |
| `expected_outcome` | `string` | no | Description of the desired final state of the environment after the task is completed, for example "Meeting is scheduled for 10am tomorrow with John Smith." |
| `query` | `string` | no | The initial query that the user issues to the assistant. |
| `global_context_variables` | `string` | no | Global context that the user provides to the assistant with the query, such as the current date and time. |
| `simulated_user_prompt` | [`SimulatedUserPrompt`](#simulateduserprompt) | no | The prompts of the simulated user. |
| `user_goals` | [`UserGoal`](#usergoal) | yes | The goals of the user, each with its associated information. |

### SimulatedUserPrompt

The prompts that drive the simulated user.

| Field | Type | Repeats | Description |
| --- | --- | --- | --- |
| `simulated_user_si` | `string` | no | The system instruction of the simulated user. |
| `simulated_user_initial_prompt` | `string` | no | Format string of the initial prompt. It takes the initial query and the multi-turn information. |
| `simulated_user_subsequent_prompt` | `string` | no | Format string of the subsequent prompts. It takes the response of the agent. |

### UserGoal

One goal of the user, with the information that only the user knows.

| Field | Type | Repeats | Description |
| --- | --- | --- | --- |
| `goal` | `string` | no | Description of the goal, for example "Book my flight". |
| `hidden_information` | `object` | no | Information that the goal needs and that only the user knows, as a mapping from name to string value, for example `{"destination": "SFO", "departure_date": "2024-01-15"}`. |

## Environment

### EnvironmentConfiguration

The configuration of the environment in which the agent works: the services,
their initial state, and the developer instruction.

| Field | Type | Repeats | Description |
| --- | --- | --- | --- |
| `available_services` | [`ToolsIdentifier`](#toolsidentifier) | yes | The services whose tools are relevant for the task. |
| `initialization` | [`Initialization`](#initialization) | no | The initialization of the environment. |
| `codebase_download_information` | [`CodebaseDownloadInformation`](#codebasedownloadinformation) | yes | The code repositories that the task downloads. |
| `developer_instruction` | [`DeveloperInstructionData`](#developerinstructiondata) | no | The developer instruction of the task and its chunks. |
| `custom_config` | `object` | no | Tool-specific settings that the other fields of the environment configuration do not cover. |

### ToolsIdentifier

Identifies the tools of one service. It holds exactly one of `connector` and
`file_path`. The released tasks and the evaluation use `connector`.

| Field | Type | Repeats | Description |
| --- | --- | --- | --- |
| `connector` | [`Connector`](#connector) | no | A service that provides several APIs, for example `ZIRA` or `GRIDWELL_DRIVE`. |
| `file_path` | `string` | no | Path of a file that holds the code of the tool definitions. |

### Connector

An enum. A connector names one service and the APIs that it provides. The
lower-case form of a value, such as `gridwell_mail`, is the name of the
service in the API runtime.

Values: `UNSPECIFIED`, `GRIDWELL_MAIL`, `ZIRA`, `GRIDWELL_CALENDAR`,
`DOCFLUENCE`, `GRIDWELL_CHAT`, `GRIDWELL_DRIVE`, `GRIDWELL_SHEETS`,
`GRIDWELL_MEET`, `SLICK`, `GRIDWELL_DOCS`, `PHOTOGRAM`, `SALESPOWER`,
`LINKEDUP`, `GITHUT`, `SHOPSTER`, `CLIPTOK`, `WHATSUP`, `GITHUT_ACTIONS`,
`SAPSPEND`, `STROPE`, `GRIDWELL_SLIDES`, `ZENHELP`, `HUBSCAPE`,
`DEVICE_SETTING`, `DEVICE_ACTIONS`, `NOTIFICATIONS`, `MESSAGES`, `PHONE`,
`NOTES_AND_LISTS`, `CONTACTS`, `GENERIC_REMINDERS`, `MEDIA_CONTROL`, `CLOCK`,
`GENERIC_MEDIA`, `STREAMIFY`.

### Initialization

The initialization of the environment before the task begins. The evaluation
builds the task setup from `install_dependencies_and_clone_repos_code` and
`setup_code`, in this order.

| Field | Type | Repeats | Description |
| --- | --- | --- | --- |
| `install_dependencies_and_clone_repos_code` | `string` | no | Code that installs dependencies and clones repositories for the task. |
| `setup_code` | `string` | no | Initialization code that sets up the environment. It mostly declares functions and fills or changes the databases of the services. |
| `code_execution_timeout_ms` | `integer` | no | CPU time, in milliseconds, that the initialization code may use. |
| `post_initialization_api_perm` | [`PostInitializationAPIPermutation`](#postinitializationapipermutation) | no | An API permutation that runs after all the initialization is done. |
| `initial_db` | `object` | no | The initial state of the services before the task begins, for example a mail inbox that holds five emails or a calendar with two events for the day. The keys are lower-case [`Connector`](#connector) values such as `gridwell_mail` and `gridwell_calendar`. Each value is an object that defines the initial state of that service, and its structure depends on the service. |
| `initial_time_utc` | `string` | no | The initial date and time of the simulation in UTC, as an RFC 3339 timestamp such as `2026-10-09T12:00:00Z`. |
| `user_local_time_zone_offset` | `string` | no | Offset of the local time of the user from UTC, in hours and minutes, for example `+03:00` or `-04:30`. |

### PostInitializationAPIPermutation

An API permutation that runs after the initialization.

| Field | Type | Repeats | Description |
| --- | --- | --- | --- |
| `code` | `string` | no | The API permutation code. |
| `package_path` | `string` | no | The package path of the permuted APIs. |
| `tool_to_schema` | `object` | no | Mapping from tool name to the JSON text of the schema of the tool. |

### CodebaseDownloadInformation

One code repository that the task downloads.

| Field | Type | Repeats | Description |
| --- | --- | --- | --- |
| `url` | `string` | no | URL of the repository. |
| `repo_id` | `string` | no | Identifier of the repository. |
| `clone_path` | `string` | no | Path at which the repository is cloned. |

### DeveloperInstructionData

The developer instruction of a task, as one text and as chunks.

| Field | Type | Repeats | Description |
| --- | --- | --- | --- |
| `instruction_text` | `string` | no | The full developer instruction. |
| `developer_instruction_chunks` | [`InstructionItem`](#instructionitem) | yes | The chunks of the full developer instruction. A chunk of type `EXPERT_DEVELOPER_INSTRUCTIONS` is not applicable. A chunk of type `BUSINESS_LOGIC_DEVELOPER_INSTRUCTIONS` is either applicable or not applicable, and an applicable chunk has rubrics that verify it. |

### InstructionItem

One developer instruction of a
[`DeveloperInstructionData`](#developerinstructiondata), with the rubrics
that verify it.

| Field | Type | Repeats | Description |
| --- | --- | --- | --- |
| `id` | `string` | no | Identifier of the instruction, for example `instruction_0`. |
| `instruction` | `string` | no | The text of the instruction. |
| `applicable` | `boolean` | no | Whether the instruction applies to the task. The verifiers ignore the rubrics of an instruction that is not applicable. The evaluation treats an absent value as true. |
| `labels` | `string` | yes | Labels of the instruction. |
| `rubrics` | [`Rubric`](#rubric) | yes | The rubrics that verify the instruction. |
| `type` | [`DeveloperInstructionType`](#developerinstructiontype) | no | The type of the instruction. |

### DeveloperInstructionType

An enum of the types of a developer instruction.

| Value | Description |
| --- | --- |
| `UNSPECIFIED_DEVELOPER_INSTRUCTIONS` | The type is not specified. |
| `BUSINESS_LOGIC_DEVELOPER_INSTRUCTIONS` | An instruction that defines constraints or response styles that cannot in general be inferred from the user prompts alone, for example "responses need to be formatted in Markdown" or "always state your name and welcome the user first". |
| `EXPERT_DEVELOPER_INSTRUCTIONS` | An instruction that helps the model solve the task better without constraining actions or response styles, for example a general method for solving the problem. |

## Verification

### VerificationConfiguration

The verification of a task. It holds the inputs of three kinds of checks: code
that runs in the same environment as the agent, a model-based check of the
database difference against the gold difference, and a model-based check of
the trace and the final response.

A task sets at most one of `reference_response` and
`reference_response_content`. The released tasks and the evaluation use
`reference_response`.

| Field | Type | Repeats | Description |
| --- | --- | --- | --- |
| `assertion_code` | `string` | no | One block of code that verifies the task. It runs in the same environment as the agent. |
| `code_execution_timeout_ms` | `integer` | no | CPU time, in milliseconds, that the verification code may use. |
| `verification_code_step_by_step_plan` | `string` | no | The step-by-step plan for verifying the task with the code. |
| `gold_db_diff` | `string` | no | The gold difference between the initial and the final database state, as JSON text. It is a list of entries of the form `{"path": ["path", "to", "key"], "d1_content": ..., "d2_content": ...}`, where `d1_content` is the initial content at the path and `d2_content` is the final content. |
| `reference_response` | `string` | no | The gold final response. |
| `reference_response_content` | `string` | no | The gold final response. |
| `rubrics` | [`Rubric`](#rubric) | yes | The rubrics of the task that do not belong to a developer instruction. Each rubric names in `rubric_verifier` the check that applies it: the database difference check, the trace check, or the final response check. |
| `final_answer_rubrics_text` | `string` | no | The rubrics for the final answer as free text. `rubrics` holds the structured form. |

### Rubric

One criterion that a verifier checks.

| Field | Type | Repeats | Description |
| --- | --- | --- | --- |
| `rubric` | `string` | no | The text of the rubric. |
| `rubric_verifier` | [`RubricVerifier`](#rubricverifier) | no | The verifier that checks the rubric. |
| `applicable` | `boolean` | no | Whether the rubric applies. The verifiers ignore a rubric that is not applicable. The evaluation treats an absent value as true. |
| `conditional` | `boolean` | no | Whether the rubric is conditional. A conditional rubric applies only to certain trajectories and contains a condition that the verifier evaluates. |
| `category` | `string` | no | Category of an instruction-following rubric, for example "Argument and outcome constraints". |

### RubricVerifier

An enum of the verifiers that check a rubric.

| Value | Description |
| --- | --- |
| `UNSPECIFIED_VERIFIER` | No verifier is named. |
| `TRACE` | The check of the trace. |
| `DB` | The check of the database difference. |
| `FINAL_RESPONSE` | The check of the final response. |

## Gold trajectories

### GoldTrajectory

A recorded conversation that solves the task correctly.

| Field | Type | Repeats | Description |
| --- | --- | --- | --- |
| `tool_call_count` | `string` | no | The number of MultiVerse tool calls in the gold trajectory, as a decimal string such as `"23"`. |
| `step_count` | `string` | no | The number of steps in the gold trajectory, as a decimal string such as `"61"`. |
| `steps` | [`Step`](#step) | yes | The steps of the gold conversation, in order. |
| `final_response` | `string` | no | The gold final response. |

### Step

One step of a gold trajectory. A step holds exactly one of `text`, `code`,
`thought`, `function_call` and `function_call_response`. It can also hold
`assistant_message_id`.

| Field | Type | Repeats | Description |
| --- | --- | --- | --- |
| `text` | [`TextStep`](#textstep) | no | A text message. |
| `code` | [`CodeStep`](#codestep) | no | Code and its output. |
| `thought` | [`ThoughtStep`](#thoughtstep) | no | A thought. |
| `function_call` | [`FunctionCall`](#functioncall) | no | A call of a function. |
| `function_call_response` | [`FunctionCall`](#functioncall) | no | The response to a call of a function. |
| `assistant_message_id` | `integer` | no | A positive integer of at most 4294967295 that groups consecutive steps into one assistant message: one text step with the role `AGENT`, followed by its complete batch of function calls. An ID is local to one trajectory and does not recur after its group ends. User text, text with an unspecified role, thoughts, code, and function-call responses do not belong to a group. The ID marks message boundaries, not concurrent execution. A step without the field belongs to no group. |

### TextStep

A text message of the conversation.

| Field | Type | Repeats | Description |
| --- | --- | --- | --- |
| `content` | `string` | no | The text. |
| `role` | [`RoleType`](#roletype) | no | The author of the text. |

### ThoughtStep

A thought recorded in the conversation.

| Field | Type | Repeats | Description |
| --- | --- | --- | --- |
| `content` | `string` | no | The text of the thought. |
| `role` | [`RoleType`](#roletype) | no | The author of the thought. |

### CodeStep

Code and the output of running it.

| Field | Type | Repeats | Description |
| --- | --- | --- | --- |
| `code` | `string` | no | The code. |
| `code_output` | `string` | no | The output of the code. |

### FunctionCall

A call of a function, or the response to one.

| Field | Type | Repeats | Description |
| --- | --- | --- | --- |
| `name` | `string` | no | The name of the function. |
| `arguments` | `object` | no | In a call, the parameters of the function and their values. In a response, the result of the function under the key `result`. Every number is stored as a float, for example `2.0`. |

### RoleType

An enum of the authors of a step.

Values: `UNSPECIFIED_ROLE`, `AGENT`, `USER`.

## Task properties

### TaskProperties

Properties that categorize a task.

| Field | Type | Repeats | Description |
| --- | --- | --- | --- |
| `edge_case_category` | [`EdgeCaseCategory`](#edgecasecategory) | no | The edge case that the task covers, for example an object that the query refers to and that is missing. |
| `task_domain` | `string` | no | The domain of the task, for example finance or coding. |
| `agent_persona` | [`AgentPersona`](#agentpersona) | no | The persona of the agent, for example software developer or sales assistant. |
| `main_capabilities` | [`MainCapability`](#maincapability) | yes | The main capabilities that the task requires of the agent, for example task execution and automation or information retrieval. |
| `task_category` | [`TaskCategory`](#taskcategory) | no | The category of the task. |
| `sub_task_category` | [`SubTaskCategory`](#subtaskcategory) | no | The sub-task category of the task, which identifies a finer slice of the data within the task category. |
| `backstory` | `string` | no | Background information about the task and the user. |
| `agent_skills_required` | `string` | yes | The agent skills that the task is curated to test. The agent must exhibit them to complete the task successfully. |
| `task_name` | `string` | no | Human-readable title of the task. |
| `scenario_type` | `string` | no | The type of the scenario in the scenario taxonomy, for example `enterprise`. |
| `scenario_name` | `string` | no | Short unique name of the scenario. |
| `task_motivation` | `string` | no | Why the task is challenging and realistic. |
| `user_narrative` | `string` | no | The full user context from which the initial database state of the environment was generated. It complements `backstory` and is shown neither to the agent nor to the user simulator. |
| `target_capabilities` | [`TargetCapability`](#targetcapability) | yes | The fine-grained capabilities that the task exercises. |
| `target_capabilities_explanation` | `string` | no | Why the task requires these capabilities. |

### TargetCapability

A fine-grained capability that the task was curated to exercise.
`main_capabilities` of [`TaskProperties`](#taskproperties) is the coarse view
of these capabilities.

| Field | Type | Repeats | Description |
| --- | --- | --- | --- |
| `id` | `string` | no | Identifier of the capability in the capability taxonomy, for example `implicit_intent_resolution`. |
| `name` | `string` | no | Human-readable name of the capability, for example "Implicit Intent Resolution". |
| `l1_category` | `string` | no | First-level category of the taxonomy, for example "Input Understanding". |
| `l2_category` | `string` | no | Second-level category of the taxonomy, for example "Intent Understanding & Input Disambiguation". |

### SubTaskCategory

The sub-task category of a task.

| Field | Type | Repeats | Description |
| --- | --- | --- | --- |
| `instruction_following_task_category` | [`InstructionFollowingTaskCategory`](#instructionfollowingtaskcategory) | no | The sub-task category of an instruction-following task. |
| `sub_task_details` | `string` | no | Additional details about the data in this sub-task category, for example the date when the data was collected. |

### TaskCategory

An enum of the task categories.

Values: `TASK_CATEGORY_UNSPECIFIED`, `USER_SIMULATION_SAMPLE`,
`INSTRUCTION_FOLLOWING_SAMPLE`.

### InstructionFollowingTaskCategory

An enum of the sub-task categories of an instruction-following task.

| Value | Description |
| --- | --- |
| `INSTRUCTION_FOLLOWING_TASK_UNSPECIFIED` | The category is not specified. |
| `INSTRUCTION_FOLLOWING_TASK_PHASE1_SAMPLE` | Developer instructions written for existing queries. |
| `INSTRUCTION_FOLLOWING_TASK_PHASE2_SAMPLE` | Developer instructions written for existing queries with an agent-driven approach. |
| `INSTRUCTION_FOLLOWING_TASK_PORTING_SAMPLE` | Ported instruction-following examples. |

### EdgeCaseCategory

An enum of the edge cases that a task covers.

Values: `NO_EDGE_CASE`, `PRE_COMPLETED_TASK`, `PARTIAL_EXECUTION`,
`FALLBACK_PATH_TRIGGERED`, `ALL_TASKS_EXECUTED`,
`NO_TASKS_EXECUTED_LACK_OF_DATA`, `NO_TASKS_EXECUTED_MISSING_ENTITY`,
`NO_TASKS_EXECUTED_PERMISSION_ISSUE`, `AMBIGUITY_OR_CONFLICT`.

### AgentPersona

An enum of the personas of the agent.

Values: `NO_PERSONA`, `SOFTWARE_DEVELOPMENT_LIFE_CYCLE`, `SALES_ASSISTANT`.

### MainCapability

An enum of the main capabilities that a task requires of the agent.

Values: `UNSPECIFIED_CAPABILITY`, `TASK_EXECUTION_AND_AUTOMATION`,
`INFORMATION_RETRIEVAL`, `MULTI_HOP_REASONING_AND_PLANNING`,
`CONTEXTUAL_UNDERSTANDING_AND_SUMMARIZATION`,
`INFORMATION_SYNTHESIS_AND_GENERATION`.

## Task set

### TaskSet

A JSON object that holds a list of tasks.

| Field | Type | Repeats | Description |
| --- | --- | --- | --- |
| `tasks` | [`Task`](#task) | yes | The tasks of the set. |
