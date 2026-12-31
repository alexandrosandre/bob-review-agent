"""One model working through a task with the read-only repository tools, answering in JSON."""
import json
import subprocess
import time

from foundry import LONG_CONTEXT_TOKENS, ModelError, NotAnswered, create_response
from repo_view import ToolError

MAX_TURNS = 48
# When the next call would carry more input tokens than this the model is told to answer: a review
# that has read this much has what it needs.
CONTEXT_TOKEN_BUDGET = 190_000
CHARS_PER_TOKEN = 3  # a low estimate, so that the size of the next call is not underestimated

REF_PARAMETER = {
    "type": "string", "enum": ["head", "base"],
    "description": "head is the pull request's code, base the code before the change.",
}


def _tool(name, description, properties):
    return {"type": "function", "name": name, "strict": True, "description": description,
            "parameters": {"type": "object", "additionalProperties": False,
                           "required": list(properties), "properties": properties}}


TOOLS = [
    _tool("read_file",
          "Read a file with line numbers, 400 lines or 24,000 characters a call; a note says which "
          "lines came back when they are not the whole file. Fails when the file does not exist at "
          "that ref.",
          {"path": {"type": "string", "description": "Path from the repository root."},
           "start_line": {"type": ["integer", "null"]},
           "end_line": {"type": ["integer", "null"]},
           "ref": REF_PARAMETER}),
    _tool("search",
          "Search tracked files with an extended regular expression (git grep -E). Returns "
          "path:line:text, 80 lines at most. Use it to find callers, definitions, tests and other "
          "uses of a name.",
          {"pattern": {"type": "string"},
           "path": {"type": ["string", "null"],
                    "description": "A directory or file to search in; null for the repository."},
           "ref": REF_PARAMETER,
           "context_lines": {"type": ["integer", "null"],
                             "description": "Lines shown around each match, 5 at most."}}),
    _tool("list_files",
          "List tracked files matching a glob such as 'services/**/*.py' or '**/AGENTS.md'.",
          {"pattern": {"type": "string"}, "ref": REF_PARAMETER}),
    _tool("file_diff",
          "Show one file's change with 12 lines of context, each line carrying its number in the "
          "new file. Use it for a file the prompt names as not shown or cut. A change too long "
          "for one call ends with a note naming the skip_lines value that continues it.",
          {"path": {"type": "string"},
           "skip_lines": {"type": ["integer", "null"],
                          "description": "Lines of this file's diff already read, or null."}}),
]


def _run_tool(repo, call):
    try:
        arguments = json.loads(call["arguments"])
        ref = arguments.get("ref") or "head"
        if call["name"] == "read_file":
            return repo.read_file(arguments["path"], arguments.get("start_line"),
                                  arguments.get("end_line"), ref)
        if call["name"] == "search":
            return repo.search(arguments["pattern"], arguments.get("path"), ref,
                               arguments.get("context_lines"))
        if call["name"] == "list_files":
            return repo.list_files(arguments["pattern"], ref)
        if call["name"] == "file_diff":
            return repo.file_diff(arguments["path"], arguments.get("skip_lines"))
        return f"error: no tool named {call['name']}"
    except subprocess.TimeoutExpired:
        return "error: the repository took too long to answer; narrow the request"
    except (ToolError, ValueError, KeyError, TypeError) as error:
        return f"error: {error}"


def _final_text(response):
    return "".join(part["text"] for item in response["output"] if item["type"] == "message"
                   for part in item["content"] if part["type"] == "output_text")


def run_agent(repo, usage, *, model, effort, instructions, task, schema_name, schema, cache_key,
              use_tools=True, after_first_call=None, deadline=None, session=None,
              context_budget=CONTEXT_TOKEN_BUDGET, service_tier=None):
    """Run the tool loop and return the model's answer, parsed from the JSON shape `schema`, and
    the number of tool calls it made. `after_first_call` is called once the first model call has
    returned, when the prompt it carried is in Azure's cache for other loops to read. `deadline`,
    a time.monotonic() value, is when the loop must be over: past it the loop fails, and so does
    a call still unanswered then. `service_tier` is the serving tier the requests of the loop ask
    Azure for, when the pass has one, until a call had to be answered at the standard tier.

    `session`, a dict with a `conversation` list, makes the loop continue that conversation: the
    task is appended to it, and so is everything the model answers, the final answer included.
    Its `tokens` is then set to what a next call would open with. A loop that fails leaves the
    conversation half written, so a caller that keeps sessions hands in a copy."""
    # Nothing is stored at Azure: every request carries the whole conversation, with the model's
    # reasoning returned encrypted and passed back as it came. A stored conversation would be
    # shorter to send, but a deployment that serves requests from any region can land a follow-up
    # where the stored response is not found.
    settings = {
        "model": model, "instructions": instructions, "reasoning": {"effort": effort},
        "store": False, "include": ["reasoning.encrypted_content"], "prompt_cache_key": cache_key,
        "text": {"format": {"type": "json_schema", "name": schema_name, "schema": schema,
                            "strict": True}},
    }
    if use_tools:
        settings.update(tools=TOOLS, parallel_tool_calls=True)
    if service_tier:
        settings["service_tier"] = service_tier
    conversation = session["conversation"] if session is not None else []
    conversation.append({"role": "user", "content": task})
    tool_calls = 0
    next_tokens = 0
    for turn in range(1, MAX_TURNS + 1):
        request = {**settings, "input": conversation}
        if deadline is not None and time.monotonic() > deadline:
            raise NotAnswered("out of time")
        if tool_calls and (next_tokens > context_budget or turn >= MAX_TURNS):
            conversation.append({"role": "user", "content": (
                "Your reading budget is used up. Call no more tools and give your final answer "
                "now, from what you have checked.")})
            request["tool_choice"] = "none"
        fallbacks = usage.flex_fallbacks
        response = create_response(request, usage, give_up_at=deadline)
        if usage.flex_fallbacks > fallbacks:
            # The call was answered at the standard tier, whose prompt cache now holds this
            # conversation and Flex's does not: the loop stays there, since each change of tier
            # pays for the whole conversation again.
            settings.pop("service_tier", None)
        if turn == 1 and after_first_call:
            after_first_call()
        calls = [item for item in response["output"] if item["type"] == "function_call"]
        if not calls:
            answer = json.loads(_final_text(response))
            if session is not None:
                conversation += response["output"]
                session["tokens"] = (response["usage"]["input_tokens"]
                                     + response["usage"]["output_tokens"])
            return answer, tool_calls
        tool_calls += len(calls)
        outputs = []
        # What the next call will carry: this call's input and output, plus the tool outputs.
        next_tokens = response["usage"]["input_tokens"] + response["usage"]["output_tokens"]
        for call in calls:
            # One answer can ask for many tools and each may take minutes.
            if deadline is not None and time.monotonic() > deadline:
                raise NotAnswered("out of time")
            output = _run_tool(repo, call)
            # One answer can ask for many files: what would take the next call into long-context
            # billing is not read.
            if next_tokens + len(output) // CHARS_PER_TOKEN > LONG_CONTEXT_TOKENS:
                output = "not read: your reading budget is used up"
            next_tokens += len(output) // CHARS_PER_TOKEN
            outputs.append({"type": "function_call_output", "call_id": call["call_id"],
                            "output": output})
        conversation += response["output"] + outputs
    raise ModelError("the model kept calling tools after it was told to answer")
