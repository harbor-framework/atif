# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tool-name classification sets and key-extraction specs for canonical fallback."""

from __future__ import annotations

type KeySpec = tuple[str, tuple[str, ...], str]

SHELL_TOOLS = frozenset(
    {
        "bash",
        "sh",
        "exec",
        "execute",
        "exec_command",
        "run_command",
        "run_terminal_cmd",
        "run_terminal_command_v2",
        "bash_command",
        "execute_bash",
        "shell",
        "shell_command",
        "local_shell",
        "local_shell_call",
        "run_shell_command",
        "execute_command",
        "terminal",
        "cmd",
        "powershell",
    }
)
SHELL_LANGS = frozenset({"bash", "sh", "shell", "zsh"})
SCRIPT_TOOLS = frozenset(
    {
        "execute_python",
        "python",
        "python_repl",
        "python_eval",
        "code_interpreter",
        "run_code",
        "run_script",
        "eval_code",
        "node_eval",
    }
)
SHELL_INPUT_TOOLS = frozenset(
    {"write_stdin", "send_input", "shell_send_input", "interact_with_shell"}
)
FILE_READ_TOOLS = frozenset(
    {
        "read",
        "read_file",
        "read_file_v2",
        "read_media",
        "view_image",
        "file_read",
        "view_file",
        "readtoolcall",
        "open_file",
        "get_file_contents",
        "read_text_file",
        "cat",
        "head",
        "tail",
    }
)
FILE_WRITE_TOOLS = frozenset(
    {
        "write",
        "edit",
        "multiedit",
        "multi_edit",
        "write_file",
        "write_to_file",
        "edit_file",
        "edit_file_v2",
        "strreplace",
        "search_replace",
        "replace_file",
        "create_file",
        "replace_file_content",
        "multi_replace_file_content",
        "apply_patch",
        "patch_file",
        "append_to_file",
        "save_file",
        "str_replace_editor",
        "notebook_edit",
        "patch",
    }
)
FILE_SEARCH_TOOLS = frozenset(
    {
        "grep",
        "grep_search",
        "code_search",
        "codebase_search",
        "semanticsearch",
        "semantic_search_full",
        "ripgrep",
        "ripgrep_raw_search",
        "search_files",
        "ast_grep",
    }
)
FILE_LIST_TOOLS = frozenset(
    {
        "glob",
        "glob_file_search",
        "ls",
        "list_dir",
        "list_directory",
        "read_directory",
        "dir_tree",
        "tree",
        "list_files",
        "find_by_name",
        "find_files",
        "find",
    }
)
FILE_MOVE_TOOLS = frozenset({"move_file", "rename_file", "mv", "copy_file", "cp"})
FILE_DELETE_TOOLS = frozenset({"delete", "delete_file", "remove_file", "rm_file", "unlink_file"})
MESSAGE_READ_TOOLS = frozenset({"read_message", "read_messages", "get_messages", "poll_messages"})
MESSAGE_SEND_TOOLS = frozenset(
    {"send_message", "sendmessage", "message_agent", "broadcast_message"}
)
DELEGATION_PREFIXES: tuple[str, ...] = (
    "transfer_to_",
    "delegate_to_",
    "handoff_to_",
    "handover_to_",
    "route_to_",
)
SUBAGENT_TOOLS = frozenset(
    {
        "task",
        "task_v2",
        "agent",
        "spawn_agent",
        "resume_agent",
        "invoke_subagent",
        "invoke_agent",
        "invoke_workflow",
        "transfer_to_agent",
        "handoff_to_agent",
        "delegate_to_agent",
        "call_agent",
        "call_subagent",
        "run_subagent",
        "subagent",
    }
)
SKILL_ACTIVATE_TOOLS = frozenset(
    {
        "skill",
        "load_skill",
        "activate_skill",
        "read_skill",
        "use_skill",
        "run_skill",
        "skill_activate",
    }
)
SKILL_REFERENCE_TOOLS = frozenset(
    {
        "skill_reference",
        "read_skill_reference",
        "view_skill",
        "get_skill_doc",
        "skill_doc",
        "reference_skill",
    }
)
SKILL_SCRIPT_TOOLS = frozenset({"skill_script", "run_skill_script", "execute_skill", "skill_exec"})
RESOURCE_DISCOVERY_TOOLS = frozenset(
    {
        "toolsearch",
        "tool_search",
        "skill_search",
        "skill_find",
        "list_skills",
        "find_skills",
        "search_skills",
        "search_marketplace",
        "list_resources",
        "read_resource",
        "get_resource",
        "describe_resource",
        "discover",
        "discover_resources",
        "list_tools",
        "list_agents",
        "list_mcp_servers",
        "get_schema",
        "get_table_schema",
        "getdynamictools",
        "resource_discovery",
    }
)
WEB_SEARCH_TOOLS = frozenset(
    {
        "search",
        "websearch",
        "web_search",
        "web_search_call",
        "search_web",
        "internet_search",
        "google_search",
        "bing_search",
        "tavily_search",
        "brave_search",
    }
)
VECTOR_SEARCH_TOOLS = frozenset(
    {
        "vector_search",
        "semantic_search",
        "headroom_retrieve",
        "retrieve",
        "rag_search",
        "query_knowledge_base",
    }
)
LOG_SEARCH_TOOLS = frozenset({"search_logs", "list_log_entries"})
SQL_SEARCH_TOOLS = frozenset({"execute_sql", "run_query", "sql_query"})
SEARCH_TOOLS = WEB_SEARCH_TOOLS | VECTOR_SEARCH_TOOLS | LOG_SEARCH_TOOLS | SQL_SEARCH_TOOLS
WEB_FETCH_TOOLS = frozenset(
    {
        "webfetch",
        "web_fetch",
        "read_url_content",
        "fetch_url",
        "curl",
        "http_get",
        "http_post",
        "http_request",
        "scrape_url",
        "browse_website",
    }
)
ELICITATION_TOOLS = frozenset(
    {
        "askuserquestion",
        "ask_question",
        "askquestion",
        "question",
        "request_user_input",
        "ask_custom_permission",
        "elicit_user",
        "ask_human",
        "human_in_the_loop",
    }
)
TIMER_TOOLS = frozenset({"schedule", "timer", "set_timer", "sleep", "wait"})
GENERATE_MEDIA_TOOLS = frozenset(
    {"generate_image", "generate_audio", "generate_video", "text_to_speech"}
)

_TASK_STATUS_SPEC: tuple[str, tuple[KeySpec, ...]] = (
    "task_status",
    (("task_id", ("task_id", "TaskId", "id"), ""),),
)
_TASK_LIST_SPEC: tuple[str, tuple[KeySpec, ...]] = ("task_list", ())
_TASK_STOP_SPEC: tuple[str, tuple[KeySpec, ...]] = (
    "task_stop",
    (("task_id", ("task_id", "TaskId", "shell_id", "id"), ""),),
)
_WEB_SEARCH_SPEC: tuple[str, tuple[KeySpec, ...]] = (
    "search",
    (("query", ("query", "Query", "q"), ""), ("source", ("source",), "web")),
)
_VECTOR_SEARCH_SPEC: tuple[str, tuple[KeySpec, ...]] = (
    "search",
    (("query", ("query", "Query", "q"), ""), ("source", ("source",), "knowledge_base")),
)
_LOG_SEARCH_SPEC: tuple[str, tuple[KeySpec, ...]] = (
    "search",
    (("query", ("query", "Query", "filter", "q"), ""), ("source", ("source",), "logs")),
)
_SQL_SEARCH_SPEC: tuple[str, tuple[KeySpec, ...]] = (
    "search",
    (
        ("query", ("sql", "query", "Query", "statement", "q"), ""),
        ("source", ("source",), "database"),
    ),
)
_WEB_FETCH_SPEC: tuple[str, tuple[KeySpec, ...]] = (
    "web_fetch",
    (("url", ("url", "Url", "uri"), ""),),
)

REQUIRED_SPEC_FIELDS: dict[str, tuple[str, ...]] = {
    "task_status": ("task_id",),
    "task_stop": ("task_id",),
    "web_fetch": ("url",),
}

SIMPLE_SPEC_DISPATCH: dict[str, tuple[str, tuple[KeySpec, ...]]] = {
    **dict.fromkeys(
        ("taskoutput", "await", "awaitshell", "wait_shell_command", "task_status", "check_status"),
        _TASK_STATUS_SPEC,
    ),
    **dict.fromkeys(("task_list", "list_tasks"), _TASK_LIST_SPEC),
    **dict.fromkeys(
        (
            "taskstop",
            "killshell",
            "kill_shell_command",
            "task_stop",
            "kill_task",
            "finish_task",
            "complete_task",
        ),
        _TASK_STOP_SPEC,
    ),
    **dict.fromkeys(WEB_SEARCH_TOOLS, _WEB_SEARCH_SPEC),
    **dict.fromkeys(VECTOR_SEARCH_TOOLS, _VECTOR_SEARCH_SPEC),
    **dict.fromkeys(LOG_SEARCH_TOOLS, _LOG_SEARCH_SPEC),
    **dict.fromkeys(SQL_SEARCH_TOOLS, _SQL_SEARCH_SPEC),
    **dict.fromkeys(WEB_FETCH_TOOLS, _WEB_FETCH_SPEC),
}

MANAGE_TASK_ALIAS: dict[str, str] = {
    "status": "task_status",
    "list": "task_list",
    "kill": "task_stop",
    "stop": "task_stop",
    "cancel": "task_stop",
}
