from typing import Any

from src.ports.llm_gateway import LLMGatewayFactoryPort, LLMGatewayPort
from src.providers.openai_client import OpenAIClient


class OpenAICompatGateway(LLMGatewayPort):
    def __init__(self, client: OpenAIClient, *, supports_tool_calling: bool = False):
        self.client = client
        self.supports_tool_calling = supports_tool_calling

    def chat_completion(
        self,
        messages: list[dict[str, Any]],
        temperature: float = 0.2,
        max_tokens: int | None = None,
        response_format: dict[str, Any] | None = None,
        extra_body: dict[str, Any] | None = None,
    ) -> str | None:
        return self.client.chat_completion(
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            response_format=response_format,
            extra_body=extra_body,
        )

    def chat_completion_with_tools(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        temperature: float = 0.2,
        max_tokens: int | None = None,
    ) -> tuple[str | None, list[dict[str, Any]] | None]:
        return self.client.chat_completion_with_tools(
            messages=messages,
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens,
        )

    def get_last_usage(self) -> dict[str, int] | None:
        return self.client.last_usage

    def get_last_raw_response_text(self) -> str | None:
        return self.client.last_raw_response_text

    def close(self) -> None:
        self.client.close()

    def probe_vision(self, *, messages: list[dict[str, Any]] | None = None) -> bool:
        return self.client.probe_vision(messages=messages)

    def probe_tool_calling(self, *, messages: list[dict[str, Any]] | None = None) -> bool:
        return self.client.probe_tool_calling(messages=messages)


class OpenAICompatGatewayFactory(LLMGatewayFactoryPort):
    def build(
        self,
        *,
        api_base_url: str,
        api_key: str,
        model_name: str,
        timeout_seconds: int,
        supports_tool_calling: bool = False,
    ) -> LLMGatewayPort:
        return OpenAICompatGateway(
            OpenAIClient(
                api_base_url=api_base_url,
                api_key=api_key,
                model_name=model_name,
                timeout=timeout_seconds,
            ),
            supports_tool_calling=supports_tool_calling,
        )
