"""Re-export every SQLModel table so SQLModel.metadata sees them on import."""
from app.models.user import User, QuotaEvent, ApiKey
from app.models.credential import ProviderCredential
from app.models.job import GenerationJob
from app.models.artifact import Artifact, ArtifactFolder, ArtifactTag
from app.models.folder import Folder
from app.models.tag import Tag
from app.models.template import Template
from app.models.audit import AuditLog
from app.models.chat import ChatConversation, ChatMessage

__all__ = [
    "User", "QuotaEvent", "ApiKey",
    "ProviderCredential",
    "GenerationJob",
    "Artifact", "ArtifactFolder", "ArtifactTag",
    "Folder", "Tag",
    "Template",
    "AuditLog",
    "ChatConversation", "ChatMessage",
]
