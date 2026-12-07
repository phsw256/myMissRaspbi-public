"""Shared response decoder copied to the Pi with the standalone worker."""


def decode_completion(payload):
    choice = payload["choices"][0]
    message = choice["message"]
    content = message.get("content")
    thought = message.get("reasoning_content") or message.get("reasoning") or ""
    if content is None:
        content = ""
    if not isinstance(content, str) or not isinstance(thought, str):
        raise ValueError("模型回复字段不是文本")
    if not thought and content.lstrip().startswith("<think>"):
        # Some compatible endpoints put thinking tags inline instead of a separate field.
        thought, closed, final = content.lstrip()[len("<think>"):].partition("</think>")
        content = final if closed else ""
    result = {"answer": content, "finish": choice.get("finish_reason"),
              "usage": payload.get("usage"), "response_model": payload.get("model")}
    if thought:
        result["reasoning_content"] = thought
    if not content.strip():
        result["error"] = ("输出达到 token 上限，尚无最终回答" if result["finish"] == "length"
                           else "模型未返回最终回答")
    return result
