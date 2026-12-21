from functools import lru_cache
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "postgresql://gie:gie_local_password_change_me@localhost:5434/gie"
    data_dir: Path = Path("./data")
    max_download_mb: int = 60
    max_documents_per_run: int = 250
    acquisition_concurrency: int = 4
    extraction_concurrency: int = 4
    request_timeout_seconds: int = 35
    per_domain_delay_seconds: float = 2.0
    user_agent: str = "GoldIntelligenceResearchBot/0.1 (+mailto:research-contact@example.com)"
    playwright_headless: bool = True
    respect_robots_txt: bool = True
    allow_unverified_license_downloads: bool = False
    ocr_enabled: bool = True
    ocr_languages: str = "eng"
    ocr_dpi: int = 200
    ocr_max_pages: int = 500
    ocr_min_page_chars: int = 30
    openalex_api_key: str = ""
    openalex_content_api_enabled: bool = False
    openalex_mailto: str = ""
    crossref_mailto: str = ""
    fred_api_key: str = ""
    twelve_data_api_key: str = ""
    embedding_model: str = "BAAI/bge-small-en-v1.5"
    embedding_dimension: int = 384
    llm_provider: str = "groq"
    llm_api_key: str = ""
    llm_base_url: str = "https://api.groq.com/openai/v1"
    llm_model: str = ""
    rag_top_k: int = 8
    rag_min_score: float = 0.15
    rag_fusion_k: int = 60
    rag_vector_weight: float = 1.0
    rag_text_weight: float = 1.0
    rag_max_per_document: int = 2
    rag_max_per_domain: int = 3
    rag_context_char_limit: int = 24000
    rag_llm_timeout_seconds: int = 60

    @property
    def raw_dir(self) -> Path:
        return self.data_dir / "raw"

    @property
    def extracted_dir(self) -> Path:
        return self.data_dir / "extracted"

    @property
    def reports_dir(self) -> Path:
        return self.data_dir / "reports"

    def ensure_dirs(self) -> None:
        for path in (self.data_dir, self.raw_dir, self.extracted_dir, self.reports_dir):
            path.mkdir(parents=True, exist_ok=True)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    settings = Settings()
    settings.ensure_dirs()
    return settings
