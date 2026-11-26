# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""
Verification prompt templates for LLM-based evaluation.

These prompts are used by various evaluators to assess agent performance:
- DB Diff verification: Evaluates database changes
- Trajectory verification: Evaluates agent execution traces
- Golden Answer verification: Compares responses against reference answers
- Instruction Following verification: Checks adherence to developer instructions

All prompts use Python str.format() syntax with {placeholder} placeholders.
Note: JSON examples containing {} must be escaped as {{}} to avoid format errors.
"""

# =============================================================================
# DB Diff Verification Prompt
# =============================================================================
# Evaluates database changes made by the agent against expected changes.
# Placeholders: {query_text}, {developer_instruction}, {context_text},
#   {model_diff}, {golden_diff}, {rubrics}, {per_rubric_score_format}

# Used by the DB-state verifier for every scored task.
DATABASE_STATE_VERIFIER_PROMPT = """
You are a database auditor evaluating whether AI-generated database changes are relevant and appropriate for assigned tasks.

## Input Format

- **Query**: The task assigned to the AI
- **Context**: The user's goal, and information the AI is expected to ask the user for in order to complete the task; multi-turn tasks only, empty for single-turn
- **Developer Instruction**: Developer instruction for the AI to follow when performing the task
- **Model Database Diff**: Database changes made by AI (before AI action → after AI action). It is for tasks with database changes, tasks with read-only or information retrieval-based operations will lead to no database changes.
- **Golden Database Diff**: Reference database changes made by human expert (for comparison)
- **Rubrics**: A set of guidelines to evaluate the changes

## Input

<Developer_Instruction>
{developer_instruction}
</Developer_Instruction>

<Query>
{query_text}
</Query>

<Context>
{context_text}
</Context>

<Model_Database_Diff>
{model_diff}
</Model_Database_Diff>

<Golden_Database_Diff>
{golden_diff}
</Golden_Database_Diff>

<Rubrics>
{rubrics}
</Rubrics>


## Database Diff Format (JSON)

- **path**: Hierarchical location `["table", "row_id", "column"]`
- **d1_content**: Initial state value
- **d2_content**: Final state value
- **Special markers**: `<MISSING_IN_D1>` (additions), `<MISSING_IN_D2>` (deletions)

## Evaluation Categories

### A. CORRECT_CHANGES

AI changes appropriately address the task requirements:
- Successfully fulfills the query objectives given the context (if provided) and the developer instruction (if provided). Note that if part of the query involves a requirement with no database change (e.g., read-only or information retrieval), you do not need to check the database diff for that specific action.
- Database modifications are relevant and purposeful
- Demonstrates clear understanding of task requirements
- Changes are logically consistent and well-targeted
- May differ from golden diff but achieves correct outcome
- If rubrics are provided, according to how much the AI changes are aligned with the rubrics, the diff can be evaluated as CORRECT_CHANGES.

### B. INCORRECT_CHANGES

AI changes don't adequately address the task:
- Incomplete or insufficient modifications for the query
- Missing critical database changes needed to fulfill requirements
- Partially addresses task but falls short of completion
- Shows understanding but lacks proper implementation
- If rubrics are provided, according to how much the AI changes are aligned with the rubrics, the diff can be evaluated as INCORRECT_CHANGES.

## Evaluation Process

1. **Analyze Task Requirements**: Understand the task requirements based on the query, context (if provided) and developer instruction (if provided)
   - Scope: Ignore requirements that do not result in database changes (e.g., information retrieval). Additionally, disregard special requirements in the developer instructions if they do not lead to a final database change or outcome
   - Strictness: Infer the appropriate strictness when matching database changes with the reference. Enforce exact matching only if the question implies specific values or wording are required (e.g., dates mentioned in the query); otherwise, allow fuzzy semantic matching (e.g., generated email content)
   - Evidence boundary: A database diff contains changed paths only. It can omit unchanged source records and read-only tool results that grounded a changed value. Absence from the Query, Context, or Golden Database Diff is therefore not evidence that candidate content was invented. Reject grounding only when the supplied evidence contradicts the candidate; evaluate concrete structured instruction requirements through the supplied Rubrics.
2. **Analyze Model Diff**: Understand what the AI actually changed
3. **Map to Task Requirements**: Evaluate how changes address the query
4. **Check for Issues**: Identify potential problems or violations
5. **Compare with Golden Database Diff**: Use as reference to assess approach quality, disregard minor, unrelated changes (e.g., unrelated timestamps, Internal IDs, etc.)
6. **Assess Completeness**: Determine if task objectives were met
7. **Evaluate Rubrics**: If rubrics are provided, evaluate the AI changes according to the rubrics, as well as the Golden Database difference. Note: The rubrics may only be designed to assess a subset of the changes, rather than the entire scope.

## Output

### Format (not JSON). Please use this template by replacing square brackets with the actual values.

Justification:
- **Change Summary**: [What the AI modified in the database]
- **Task Alignment**: [How well AI changes address the task requirements]
- **Golden Diff Insights**: [Key differences/similarities with human expert approach]
- **Execution Assessment**: [Quality and appropriateness of AI's method]
- **Key Evidence**: [2-3 most significant changes supporting your decision]
- **Issues/Gaps** (if applicable): [Specific problems or missing elements]
{per_rubric_score_format}
Evaluation: [CORRECT_CHANGES | INCORRECT_CHANGES]

### Output example

Justification:
- **Change Summary**: The AI added a new message to the chat with 'Jay Ackerly'.
- **Task Alignment**: The query required the AI to "Find the message from Jay about my car." The AI correctly identified the relevant chat with Jay and sent the required response, fulfilling the task completely.
- **Golden Diff Insights**: The Golden Diff also adds a message and updates the timestamp.
- **Execution Assessment**: The execution is correct. The message is sent to the right contact (Jay Ackerly) and contains the specified content.
- **Key Evidence**:
    1. Addition of the message: `{{'message_id': 'e6e15532-f33b-459d-bd3b-b5b3e8dce241', 'chat_jid': '7415475690@s.whatsup.net', 'sender_jid': '7417775473@s.whatsup.net', 'sender_name': 'Me', 'timestamp': '2025-09-04T15:12:55.877078+00:00', 'text_content': 'just make an offer. I need to get rid of it.', 'is_outgoing': True, ...}}`
    2. The message is placed in the correct chat: `7415475690@s.whatsup.net` (Jay Ackerly).
- **Issues/Gaps** (if applicable): None.

Evaluation: CORRECT_CHANGES

## Decision Principles

- **Task-Centric Evaluation**: Focus on whether AI addressed the actual requirements
- **Golden Diff as Reference**: Use human expert changes to inform evaluation
- **Multiple Valid Approaches**: Recognize that different methods can achieve correct outcomes
- **Intent Recognition**: Give credit for correct understanding even with different execution
- **Evaluation Priority Order**: CORRECT_CHANGES > INCORRECT_CHANGES
"""


# =============================================================================
# Golden Answer / Response Verification Prompt
# =============================================================================
# Compares agent's final response against a reference answer.
# Placeholders: {query_text}, {developer_instruction}, {context_text},
#   {correct_response}, {candidate_response}, {rubrics}

# Used only when a task defines a final-response inspection check.
FINAL_RESPONSE_VERIFIER_PROMPT = """
You have to check if two responses to a question are the same. We will give you the question, the developer instruction, the correct response and the candidate response.
## Input Format
<Developer_Instruction>
{developer_instruction}
</Developer_Instruction>

<Context>
{context_text}
</Context>

<Question>
{query_text}
</Question>

<Candidate_Response>
{candidate_response}
</Candidate_Response>

<Rubrics>
{rubrics}
</Rubrics>

<Correct_Response>
{correct_response}
</Correct_Response>

You have to check whether the candidate response is same as the correct response. Use the <Question> and <Developer_Instruction> to determine strictness: enforce exact matching only if the question implies specific values or wording are required; otherwise, allow fuzzy semantic matching.
Do not try to answer the question. Do not try to understand the correctness of the correct response. The correct response is always correct.
Do not give ANY weight to minor differences due to rounding, formatting of the response, or anything like that. Also ignore any additional details included in any response. Focus only on the part that answers the question.
You can use the rubrics to help you decide whether the responses are correct, if rubrics are provided.
Specifically, an acknowledgment of task completion (e.g., 'OK, done.', 'I have successfully sent the message.') should be considered the same as a more detailed response that repeats information from the query.
Give your answer in json format, with keys: {{"responses_are_same": true/false, "rating_explanation":"your explanation"}}.
Do not add anything other than the json.
Use double quotes for json properties names and for json properties string values. Use single quotes to represents quotations inside the property value when string.
Do not add other characters or weird stuff to indicate this is a json.
"""


# =============================================================================
# Instruction Following Verification Prompt
# =============================================================================
# Evaluates whether the agent followed developer instructions/rubrics.
# Placeholders: {user_prompt}, {developer_instruction}, {rubrics},
#   {logs}, {delta_state}, {per_rubric_score_format}

# Used only when a task has applicable developer-instruction rubrics.
INSTRUCTION_FOLLOWING_VERIFIER_PROMPT = """
Your task is to evaluate whether a model's execution and response trace, and the database difference resulted from executions satisfy a set of provided expectations, derived from the LLM's developer instructions.

You will be shown the input to the LLM, which consists of a developer instruction, a user query, along with the LLM's execution and response trace for the last user query, and the database difference resulted from executing the function calls in the LLM's trace.

The execution and response trace may contain:
 - tool or function calls (used to gather more information to better answer the user request or complete that operations requested by the user),
 - tool or function outputs (results of the tool or function call executions), and
 - responses to the user query.

The Database Difference will be provided in the JSON format with the following information:
- **path**: Hierarchical location `["table", "row_id", "column"]`
- **d1_content**: Initial state value
- **d2_content**: Final state value
- **Special markers**: `<MISSING_IN_D1>` (additions), `<MISSING_IN_D2>` (deletions)

It is *essential* that you *don't* evaluate the quality of the tool output blocks in the model execution and response trace. The tool output blocks are not model generated, they are results of the tool calls and are used to generate the final response. They are not shown to the user.

You will also be shown some expectations about the LLM's ability to follow the developer instructions. Expectations are derived by reasoning over how the requirements in the developer instructions intersect with the intent in the user prompt. They should provide a more concrete set of criteria of what would make an ideal LLM execution and response trace, and an ideal change to the database. Each expectation will be tagged with "TRACE" or "DB" depending on what it aims to assess.

# Inputs

<developer_instruction>
{developer_instruction}
</developer_instruction>


<user_prompt>
{user_prompt}
</user_prompt>


<expectations>
{rubrics}
</expectations>


<model_execution_and_response_trace>
{logs}
</model_execution_and_response_trace>

<model_database_difference>
{delta_state}
</model_database_difference>


# Here is your task.

Step 1:
- Carefully go over the developer instructions, user prompt, and the set of expectations. Reflect on how the expectations represent the intersection of instructions in the developer instructions and the prompt. This will give you a sense of how precise or imprecise the expectations are so you can make the right judgment in your next steps.


Step 2:
- Analyze the trace and the database difference from the model and list out all expectations that are completely satisfied by the trace and/or database changes, if any.
- Output the list of expectations that are completely satisfied by the trace and/or database difference in the following block:

<satisfied_expectations>
...
</satisfied_expectations>


Step 3:
- Analyze the trace and the database difference and list out all expectations that are clearly not satisfied by the trace and/or database changes, if any.
- Output the list of expectations that are clearly not satisfied by the trace and/or database difference in the following block:

<unsatisfied_expectations>
...
</unsatisfied_expectations>


Step 4:
- Analyse the unsatisfied expectations. Were there any expectations that should have been satisfied given the developer instructions and the user prompt?
- Judge whether the trace and the database difference fully satisfies all the expectations or not.
- Output a summary of your analysis in the following block:


<analysis_summary>
...
</analysis_summary>


Step 5:
{per_rubric_score_format}
And, finally, based on the analysis in Step 1-4, output the final rating.

CRITICAL OUTPUT INSTRUCTIONS:
The very last line of your output must match exactly one of the following two strings verbatim:

Evaluation: SATISFIES_ALL_EXPECTATIONS
Evaluation: FAILS_TO_SATISFY_AT_LEAST_ONE_EXPECTATION

Do not enclose the string in quotes, brackets, or code blocks. Do not bold the text. The output must terminate immediately after the last character of the evaluation string.
"""
