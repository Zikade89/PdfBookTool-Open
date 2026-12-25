"""Non-secret configuration for optional OCR providers."""

from dataclasses import dataclass
from urllib.parse import urlsplit

#: 本机地址可以用 http（本机 vLLM/推理服务没有 TLS）；远程地址一律必须 https。
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})


def is_loopback_url(url: str) -> bool:
    """Whether a base URL points at this machine (http allowed there)."""

    parsed = urlsplit(str(url or ""))
    host = (parsed.hostname or "").lower()
    return host in LOOPBACK_HOSTS


@dataclass(frozen=True)
class ProviderSettings:
    """OpenAI-compatible provider configuration without an API key."""

    api_base_url: str
    model: str
    secret_reference: str

    def __post_init__(self) -> None:
        parsed = urlsplit(self.api_base_url)
        loopback = is_loopback_url(self.api_base_url)
        if parsed.scheme not in (("http", "https") if loopback else ("https",)) or not parsed.netloc:
            raise ValueError(
                "本机地址（127.0.0.1/localhost）可以用 http，其它地址必须用 https"
            )
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("OCR API endpoint must be a plain base URL")
        if not self.model.strip():
            raise ValueError("OCR model is required")
        # 本机服务不需要密钥；远程服务必须有引用，否则界面无从加载密钥。
        if not self.secret_reference.strip() and not loopback:
            raise ValueError("OCR secret reference is required")

    @property
    def destination_origin(self) -> str:
        parsed = urlsplit(self.api_base_url)
        return f"{parsed.scheme}://{parsed.netloc}"

    @property
    def chat_completions_url(self) -> str:
        base = self.api_base_url.rstrip("/")
        suffix = "/chat/completions"
        return base if base.endswith(suffix) else f"{base}{suffix}"

    def to_dict(self) -> dict[str, str]:
        """Return persistable provider settings without any secret material."""

        return {
            "api_base_url": self.api_base_url,
            "model": self.model,
            "secret_reference": self.secret_reference,
        }
