import os
from dotenv import load_dotenv
from langchain_openai import AzureChatOpenAI

load_dotenv()


def _require(name: str) -> str:
    val = os.getenv(name)
    if not val:
        raise ValueError(f"Missing required environment variable: {name}")
    return val


def get_llm() -> AzureChatOpenAI:
    # Enforce Azure only
    provider = os.getenv("LLM_PROVIDER", "").lower()
    if provider != "azure":
        raise ValueError("LLM_PROVIDER must be 'azure'")

    endpoint = _require("AZURE_OPENAI_ENDPOINT")
    api_version = _require("AZURE_OPENAI_API_VERSION")
    deployment = _require("AZURE_OPENAI_DEPLOYMENT")
    api_key = _require("AZURE_OPENAI_API_KEY")

    return AzureChatOpenAI(
        azure_endpoint=endpoint,
        api_version=api_version,
        deployment_name=deployment,
        api_key=api_key,
        temperature=0.1,
        max_retries=2,
        request_timeout=60,
    )