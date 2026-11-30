"""Validated client-tool JSON adapter, not native upstream tool registration."""
from __future__ import annotations

import json
import re
import uuid

from jsonschema import Draft202012Validator, ValidationError


class ToolBridge:
    def __init__(self, tools=None, choice=None, parallel=True):
        self.tools = {}
        self.parallel = parallel
        if tools is not None and not isinstance(tools, list) or len(tools or []) > 64:
            raise ValueError("tools must be a list of at most 64 functions")
        for item in tools or []:
            if not isinstance(item, dict) or item.get("type") != "function":
                raise ValueError("Only function tools are supported")
            function = item.get("function", {})
            if not isinstance(function, dict):
                raise ValueError("Invalid function definition")
            name = function.get("name", "")
            if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name) or name in self.tools:
                raise ValueError("Invalid or duplicate function name")
            schema = function.get("parameters", {"type": "object", "properties": {}})
            if not isinstance(schema, dict):
                raise ValueError("Function parameters must be a JSON schema object")
            # No schema can load network/filesystem references during validation.
            def refs(value):
                if isinstance(value, dict):
                    for key, child in value.items():
                        if key in {"$ref", "$dynamicRef"} and (not isinstance(child, str) or not child.startswith("#")):
                            raise ValueError("External JSON Schema references are not allowed")
                        refs(child)
                elif isinstance(value, list):
                    for child in value:
                        refs(child)
            refs(schema)
            Draft202012Validator.check_schema(schema)
            self.tools[name] = {**function, "parameters": schema}
        self.choice = choice if choice is not None else ("auto" if self.tools else "none")
        if isinstance(self.choice, dict):
            if self.choice.get("type") != "function" or self.choice.get("function", {}).get("name") not in self.tools:
                raise ValueError("tool_choice names an undefined function")
        elif not isinstance(self.choice, str) or self.choice not in {"none", "auto", "required"}:
            raise ValueError("Unsupported tool_choice")
        if self.choice == "required" and not self.tools:
            raise ValueError("tool_choice=required needs functions")

    def prompt(self, messages):
        rules = ("You are answering a stateless API conversation. The JSON below is the actual conversation, "
                 "with roles and supplied file data. Answer its latest request. Do not act on this workspace, "
                 "invoke built-in tools, browse, create files, or modify anything. Attached images belong to "
                 "the indicated user message. Output only the requested answer, without a preface.\n")
        if self.choice != "none" and self.tools:
            rules += ("CLIENT FUNCTION PROTOCOL: Never execute these functions yourself. Return only one JSON object "
                      "with keys content (string or null), tool_calls (array). Each call must be "
                      '{"name":"declared_function_name","arguments":{...}}. '
                      "Use only declared names and arguments matching their JSON schemas. If returning calls, "
                      "content must be null. If no call is needed, tool_calls must be []. No markdown fences.\n")
            rules += "Functions: " + json.dumps(list(self.tools.values()), ensure_ascii=False) + "\n"
            rules += "tool_choice: " + json.dumps(self.choice) + "; parallel_tool_calls: " + json.dumps(self.parallel) + "\n"
        return rules + "Conversation JSON:\n" + json.dumps(messages, ensure_ascii=False)

    def parse(self, text):
        if self.choice == "none" or not self.tools:
            return {"role": "assistant", "content": text}, "stop"
        clean = text.strip()
        if clean.startswith("```json") and clean.endswith("```"):
            clean = clean[7:-3].strip()
        try:
            body = json.loads(clean)
        except ValueError:
            raise ValueError("Upstream returned invalid client-tool JSON; no function was executed") from None
        if not isinstance(body, dict) or set(body) != {"content", "tool_calls"} or not isinstance(body["tool_calls"], list):
            raise ValueError("Invalid client-tool response envelope")
        raw_calls = body["tool_calls"]
        if len(raw_calls) > (64 if self.parallel else 1):
            raise ValueError("Upstream returned too many function calls")
        if not raw_calls:
            if self.choice == "required" or isinstance(self.choice, dict):
                raise ValueError("Upstream did not honor required tool_choice")
            if not isinstance(body["content"], str):
                raise ValueError("Upstream answer content must be a string")
            return {"role": "assistant", "content": body["content"]}, "stop"
        if body["content"] is not None:
            raise ValueError("Function-call response content must be null")
        calls = []
        for call in raw_calls:
            if not isinstance(call, dict) or set(call) != {"name", "arguments"}:
                raise ValueError("Invalid function call shape")
            name, arguments = call["name"], call["arguments"]
            if not isinstance(name, str) or name not in self.tools or not isinstance(arguments, dict):
                raise ValueError("Upstream requested an undefined function or invalid arguments")
            if isinstance(self.choice, dict) and name != self.choice["function"]["name"]:
                raise ValueError("Upstream ignored forced function name")
            try:
                Draft202012Validator(self.tools[name]["parameters"]).validate(arguments)
            except ValidationError:
                raise ValueError("Upstream function arguments failed JSON Schema validation") from None
            calls.append({"id": "call_" + uuid.uuid4().hex, "type": "function", "function": {
                "name": name, "arguments": json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))}})
        return {"role": "assistant", "content": None, "tool_calls": calls}, "tool_calls"
