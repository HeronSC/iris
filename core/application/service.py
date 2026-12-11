# File: core/application/service.py

from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any


from core.application.contracts import (
    IrisEvent,
    ActionSuggestion,
    ConfirmationContent,
    ConversationContent,
    DetailContent,
    ErrorContent,
    IrisMessage,
    IrisResponse,
    IrisStatus,
    MessageRole,
    TopicContext,
)
from core.assistant.action_commands import ActionCommandHandler
from core.assistant.coordinator import AssistantCoordinator, CoordinatorTurn
from core.assistant.command_handler import CommandHandler
from core.assistant.conversation_synonyms import ConversationSynonymStore
from core.assistant.index_commands import IndexCommandHandler
from core.assistant.knowledge_commands import KnowledgeCommandHandler
from core.assistant.knowledge_provider import KnowledgeRecallProvider
from core.assistant.intent_example_store import IntentExampleStore
from core.assistant.intent_router import IntentRouter
from core.assistant.memory_commands import MemoryCommandHandler
from core.assistant.models_command import ModelsCommandHandler
from core.assistant.permissions_command import PermissionsCommandHandler
from core.actions.bootstrap import build_action_layer, search_client_from
from core.actions.implementations.market_run import MarketRunAction
from core.market.factory import build_market_research
from core.actions.changes import ChangeLedger
from core.assistant.backup_command import BackupCommandHandler
from core.assistant.changes_command import ChangesCommandHandler
from core.assistant.context_command import ContextCommandHandler
from core.assistant.learning import LearningLoop
from core.actions.bootstrap import document_search_config
from core.documents.roots import probe_roots
from core.scheduler.jobs import audit_retention
from core.assistant.eval_command import EvalCommandHandler
from core.assistant.principles_command import PrinciplesCommandHandler
from core.assistant.uncensored_command import UncensoredCommandHandler
from core.assistant.voice_command import VoiceCommandHandler
from core.knowledge.principles import PrincipleService
from core.assistant.tool_progress import describe_tool_event
from core.assistant.stop_command import StopCommandHandler
from core.cameras import CameraService
from core.voice import SpokenNotifier, VoiceService
from core.nas import NasService
from core.code import CodeService
from core.knowledge.scopes import resolve_scope, visible_scopes
from core.projects import ProjectService
from core.context import build_context_service
from core.assistant.corrections_command import CorrectionsCommandHandler
from core.assistant.workflow_command import WorkflowCommandHandler
from core.llm.budget import LatencyBudget
from core.assistant.market_command import PROFILE_BUTTONS, MarketCommandHandler
from core.assistant.schedule_command import ScheduleCommandHandler
from core.assistant.pending_action_manager import PendingActionManager
from core.assistant.project_command import ProjectCommandHandler
from core.assistant.request_kinds import TurnRelationship
from core.assistant.proposal_commands import ProposalCommandHandler
from core.assistant.save_command import SaveCommandHandler
from core.assistant.keep_command import KeepCommandHandler
from core.assistant.search_commands import SearchCommandHandler
from core.assistant.session_commands import SessionCommandHandler
from core.assistant.tools_command import ToolsCommandHandler
from core.assistant.watch_command import WatchCommandHandler
from core.assistant.topic_commands import TopicCommandHandler
from core.assistant.prompting import PROMPT_CANCEL_TOKEN, PromptRequest, PromptType
from core.assistant.workflows import MemoryReviewWorkflow, SessionCloseWorkflow
from core.application.instance_lock import InstanceLock
from core.audit.logger import AuditLogger
from core.audit.stream import AuditStream
from core.config.loader import ConfigError, ConfigLoader
from core.conversation.context_builder import ContextBuilder
from core.conversation.session import ConversationSession
from core.conversation.creations import CreationStore
from core.conversation.session_manager import SessionManager
from core.conversation.session_repository import SessionRepository
from core.conversation.persistent_memory import MemoryConfig, TopicMemoryService
from core.documents.catalog import DocumentCatalog
from core.documents.extractors.csv_extractor import CsvExtractor
from core.documents.extractors.docx_extractor import DocxExtractor
from core.documents.extractors.eml_extractor import EmlExtractor
from core.documents.extractors.excel_extractor import ExcelExtractor
from core.documents.extractors.pdf_extractor import PdfExtractor
from core.documents.extractors.text_extractor import TextExtractor
from core.documents.models import DocumentSearchConfig
from core.documents.embeddings import DocumentEmbeddingConfig, DocumentEmbeddingIndex
from core.documents.ocr import OcrService, VisionOcr, WindowsOcr
from core.documents.query_parser import FileSearchQueryParser, QueryParserConfig
from core.documents.scanner import DocumentScanner
from core.documents.search_service import DocumentSearchService
from core.documents.watch import DocumentWatchService
from core.knowledge import EmbeddingConfig, KnowledgeGraph, KnowledgeRetriever, MemoryEmbeddingIndex
from core.knowledge.hypotheses import HypothesisTracker
from core.knowledge.review import KnowledgeReviewWorkflow
from core.llm.metrics import RequestMetricsStore
from core.assistant.why_command import WhyCommandHandler
from core.observability import bind_request, clear_request, current_request_id, log_dir_for
from core.observability.logging_setup import LOG_FILE_NAME, redact_for_log
from core.llm.ollama_client import OllamaClient, OllamaClientError
from core.llm.router import ModelRouter, ModelRoutes
from core.profile.loader import AssistantMemoryError, MemoryLoader
from core.profile.proposal_generator import MemoryProposalGenerator
from core.profile.proposal_reviewer import MemoryProposalReviewer
from core.profile.proposal_store import MemoryProposalStore
from core.profile.store import MemoryStore
from core.profile.update_service import MemoryUpdateService
from core.profile.writer import MemoryWriter
from core.state.search_result_context import SearchResultContext
from core.storage.backups import DEFAULT_KEEP, BackupService
from core.storage.sqlite_database import SQLiteDatabase
from core.system.applications import ApplicationCatalog
from core.system.limits import llm_options
from core.system.places import KnownFolder, find_folders, root_subfolders, vscode_folders
from core.tools.mcp_client import McpManager, load_server_configs
from core.tools.models import PermissionLevel, ToolDefinition, ToolKind
from core.permissions.policy import PermissionPolicy
from core.permissions.secrets import SecretStore
from core.tools.audit import ToolAuditor
from core.host.health import HOST_DESKTOP, HOST_SERVICE, health_report
from core.host.service import probe_host
from core.server.app import DEFAULT_HOST, DEFAULT_PORT
from core.server.auth import SECRET_PREFIX, TOKEN_HEADER
from core.results.models import from_json_list
from core.results.render import to_detail
from core.scheduler.defaults import ensure_default_jobs
from core.scheduler.jobs import MARKET_RESEARCH, build_jobs, market_morning
from core.scheduler.service import ScheduleService
from core.watchers import InboxNotifier, LogNotifier, QuietHours, ToastNotifier, WatcherService
from core.watchers.checks import register_kinds
from core.watchers.knowledge_checks import KNOWLEDGE_KINDS
from core.watchers.models import Notification, WatcherContext
from core.workflows.invokers import agent_invoker, executor_confirmer, executor_previewer
from core.workflows.runner import WorkflowRunner
from core.workflows.service import WorkflowService

import structlog

logger = structlog.get_logger(__name__)


EventHandler = Callable[[IrisEvent], None]


class _NoopCommandHandler:
    def handle(self, user_input: str, state: dict[str, object]) -> bool:
        _ = user_input, state
        return False


class _NoopNaturalLanguageHandler(_NoopCommandHandler):
    def handle_natural_language(self, user_input: str) -> bool:
        _ = user_input
        return False


def command_suggestions(pairs: Any) -> list[ActionSuggestion]:
    suggestions = []
    for index, pair in enumerate(pairs):
        if isinstance(pair, (list, tuple)) and len(pair) == 2 and str(pair[0]).strip() and str(pair[1]).strip():
            suggestions.append(ActionSuggestion(id=f"command-{index}", label=str(pair[0]), payload={"command": str(pair[1])}))
    return suggestions


class IrisApplication:
    def __init__(self, config_path: Path | None = None, prompt_provider: Callable[[PromptRequest | str], str] | None = None) -> None:
        self.config_path = config_path or (Path(__file__).resolve().parents[1] / "config.json")
        self.prompt_provider = prompt_provider
        self._active_prompt_provider: Callable[[PromptRequest | str], str] | None = None
        self.event_handler: EventHandler | None = None
        self._active_event_handler: EventHandler | None = None
        self._streamed_message_counts: dict[tuple[MessageRole, str], int] = {}
        self._current_status: IrisStatus = IrisStatus.READY
        self._conversation_override_message: str | None = None
        self._detail_type_override: str | None = None
        self._detail_content_override: str | None = None
        self._detail_title_override: str | None = None
        self._detail_metadata_override: dict[str, Any] = {}
        self._detail_actions_override: list[ActionSuggestion] = []
        self._active_slash_command: str | None = None
        self._last_user_message: str = ""
        self._active_topic_id: str | None = None
        self._active_topic_title: str | None = None
        self._topic_counter = 0
        self._section_counter = 0
        self.initialized = False
        self.instance_lock: InstanceLock | None = None
        self.startup_cancel = threading.Event()
        self.startup_status_handler: Callable[[str], None] | None = None
        self.startup_messages: list[IrisMessage] = []
        self.startup_actions: list[ActionSuggestion] = []
        self.topic_memory_service: TopicMemoryService | None = None
        self._last_coordinator_turn: CoordinatorTurn | None = None

        self.topic_handler: CommandHandler = _NoopCommandHandler()
        self.save_handler: CommandHandler = _NoopCommandHandler()
        self.keep_handler: CommandHandler = _NoopCommandHandler()
        self.creations: CreationStore | None = None
        self.session_handler: CommandHandler = _NoopCommandHandler()
        self.proposal_handler: CommandHandler = _NoopCommandHandler()
        self.memory_handler: CommandHandler = _NoopCommandHandler()
        self.index_handler: CommandHandler = _NoopCommandHandler()
        self.search_handler: CommandHandler = _NoopNaturalLanguageHandler()
        self.action_handler: CommandHandler = _NoopNaturalLanguageHandler()
        self.project_handler: CommandHandler = _NoopCommandHandler()
        self.knowledge_handler: CommandHandler = _NoopCommandHandler()
        self.tools_handler: CommandHandler = _NoopCommandHandler()
        self.models_handler: CommandHandler = _NoopCommandHandler()
        self.uncensored_handler: CommandHandler = _NoopCommandHandler()
        self.voice_handler: CommandHandler = _NoopCommandHandler()
        self.why_handler: CommandHandler = _NoopCommandHandler()
        self.watch_handler: CommandHandler = _NoopCommandHandler()
        self.permissions_handler: CommandHandler = _NoopCommandHandler()
        self.schedule_handler: CommandHandler = _NoopCommandHandler()
        self.market_handler: CommandHandler = _NoopCommandHandler()
        self.backup_handler: CommandHandler = _NoopCommandHandler()
        self.changes_handler: CommandHandler = _NoopCommandHandler()
        self.stop_handler: CommandHandler = _NoopCommandHandler()
        self.context_handler: CommandHandler = _NoopCommandHandler()
        self.context_service = None
        self.workflow_handler: CommandHandler = _NoopCommandHandler()
        self.corrections_handler: CommandHandler = _NoopCommandHandler()
        self.principles_handler: CommandHandler = _NoopCommandHandler()
        self.eval_handler: CommandHandler = _NoopCommandHandler()
        self.last_request_id: str | None = None
        self.attached_host: dict[str, Any] | None = None

    def initialize(self, event_handler: EventHandler | None = None) -> None:
        self.event_handler = event_handler
        self._response_messages: list[IrisMessage] = []
        try:
            self.config_loader = ConfigLoader(self.config_path)
            self.config = self.config_loader.load()
            memory_loader = MemoryLoader(self.config["memory_path"])
            memory_data = memory_loader.load()
        except (ConfigError, AssistantMemoryError) as error:
            self._emit_message(MessageRole.ERROR, f"Assistant could not start: {error}", IrisStatus.ERROR)
            raise

        self._wait_for_previous_shutdown()
        self.store = MemoryStore(memory_data)
        self.writer = MemoryWriter(self.config["memory_path"])
        context_builder = ContextBuilder(self.config["assistant_name"], self.store)
        ollama_client = OllamaClient(
            self.config["llm_server"],
            self.config["model"],
            timeout_seconds=self.config.get("llm_timeout_seconds", 30.0),
            default_options=llm_options(self.config),
        )
        metrics_path = self.config.get("metrics_path") or Path(self.config["memory_path"]).parent / "Metrics" / "metrics.db"
        try:
            self.request_metrics: RequestMetricsStore | None = RequestMetricsStore(SQLiteDatabase(metrics_path))
        except (OSError, ValueError, RuntimeError, TypeError) as error:
            logger.warning("Model metrics disabled: %s", error)
            self.request_metrics = None
        self.model_router = ModelRouter(
            ollama_client,
            ModelRoutes.from_config(self.config),
            metrics=self.request_metrics,
            request_id_provider=current_request_id,
        )
        self.ollama_client = self.model_router
        session = ConversationSession(max_messages=8)
        self.session_repository = SessionRepository(
            self.config.get("session_path") or Path(__file__).resolve().parents[1] / "sessions",
            assistant_name=self.config["assistant_name"],
            model=self.config["model"],
        )
        self.session_manager = SessionManager(self.session_repository)
        conversation_config = self.config.get("conversation", {}) if isinstance(self.config, dict) else {}
        resume_last_session = bool(conversation_config.get("resume_last_session", False)) if isinstance(conversation_config, dict) else False
        if resume_last_session:
            recent_session_id = self.session_manager.get_most_recent_session_id()
            if recent_session_id is not None:
                self.session_manager.resume_session(recent_session_id)
            else:
                self.session_manager.start_session(title="New Session")
        else:
            self.session_manager.start_session(title="New Session")

        self.coordinator = AssistantCoordinator(
            self.config["assistant_name"],
            self.store,
            self.config,
            context_builder=context_builder,
            ollama_client=self.ollama_client,
            session=session,
            session_manager=self.session_manager,
        )

        memory_config = MemoryConfig.from_config(self.config)
        if memory_config.enabled:
            self.topic_memory_service = TopicMemoryService(memory_config)
            self.topic_memory_service.namer = self._name_topic_with_model
            self.topic_handler = TopicCommandHandler(self.topic_memory_service, output=self._sink)
            self.coordinator.topic_memory_service = self.topic_memory_service
        else:
            self.topic_memory_service = None
            self.topic_handler = _NoopCommandHandler()

        knowledge_path = self.config.get("knowledge_path") or memory_config.database_path.parent / "knowledge.db"
        knowledge_database = SQLiteDatabase(knowledge_path)
        self.knowledge = KnowledgeGraph(knowledge_database)
        self.hypotheses = HypothesisTracker(self.knowledge)
        self.embedding_index = MemoryEmbeddingIndex(
            knowledge_database,
            self.model_router,
            EmbeddingConfig.from_config(self.config),
        )
        self.knowledge_retriever = KnowledgeRetriever(knowledge_database, embeddings=self.embedding_index)

        knowledge_cfg = self.config.get("general_knowledge", {}) if isinstance(self.config, dict) else {}
        recall_enabled = bool((knowledge_cfg.get("enabled", {}) or {}).get("recall", True))
        if recall_enabled:
            self.coordinator.general_knowledge_router.register(
                KnowledgeRecallProvider(self.knowledge_retriever, scopes=self._visible_scopes)
            )

        self.project_service = ProjectService(Path(self.config["memory_path"]), store=self.store)
        self.project_handler: CommandHandler = ProjectCommandHandler(output=self._sink, service=self.project_service)
        self.save_handler: CommandHandler = SaveCommandHandler(output=self._sink)
        proposal_store = MemoryProposalStore(self.config.get("proposal_path") or Path(__file__).resolve().parents[1] / "memory" / "proposals")
        audit_folder = Path(self.config.get("audit_path") or Path(__file__).resolve().parents[1] / "audit")
        self.audit_stream = AuditStream(audit_folder)
        audit_logger = AuditLogger(audit_folder)
        self.secrets = SecretStore(
            index_path=Path(self.config["memory_path"]).parent / "Configuration" / "secrets.json"
        )
        self.knowledge_review = KnowledgeReviewWorkflow(self.hypotheses, audit_logger=audit_logger)
        self.knowledge_handler: CommandHandler = KnowledgeCommandHandler(
            self.knowledge_review,
            output=self._sink,
            actor=str(self.config.get("assistant_user", "user")),
            embeddings=self.embedding_index,
            export_folder=Path(self.config["memory_path"]).parent / "Exports",
            scope_resolver=self._resolve_scope,
        )
        proposal_generator = MemoryProposalGenerator(self.ollama_client)
        reviewer = MemoryProposalReviewer()
        update_service = MemoryUpdateService(self.config["memory_path"], proposal_store, audit_logger, memory_store=self.store)
        close_workflow = SessionCloseWorkflow(
            session_manager=self.session_manager,
            proposal_store=proposal_store,
            proposal_generator=proposal_generator,
            config=self.config,
            store=self.store,
        )
        review_workflow = MemoryReviewWorkflow(
            session_manager=self.session_manager,
            proposal_store=proposal_store,
            proposal_generator=proposal_generator,
            reviewer=reviewer,
            update_service=update_service,
            store=self.store,
        )
        self.session_handler: CommandHandler = SessionCommandHandler(
            self.session_manager,
            self.session_repository,
            close_workflow=close_workflow,
            output=self._sink,
        )
        self.memory_handler: CommandHandler = MemoryCommandHandler(
            proposal_store,
            review_workflow=review_workflow,
            output=self._sink,
        )
        self.proposal_handler: CommandHandler = ProposalCommandHandler(
            proposal_store,
            session_manager=self.session_manager,
            proposal_generator=proposal_generator,
            output=self._sink,
        )

        document_cfg = self.config.get("document_search", {}) if isinstance(self.config, dict) else {}
        document_config = DocumentSearchConfig(
            roots=document_cfg.get("roots", []),
            directory_groups={
                str(key): set(value)
                for key, value in document_cfg.get("directory_groups", {}).items()
            },
            excluded_directories=set(document_cfg.get("excluded_directories", [])),
            supported_extensions=set(document_cfg.get("supported_extensions", [])),
            max_file_size_mb=int(document_cfg.get("max_file_size_mb", 100)),
            excluded_directory_prefixes=set(document_cfg.get("excluded_directory_prefixes", [])),
        )
        document_db = SQLiteDatabase(document_cfg.get("catalog_path") or Path(__file__).resolve().parents[1] / "index" / "documents.db")
        document_catalog = DocumentCatalog(document_db)
        self.document_catalog = document_catalog
        data_root = Path(self.config["memory_path"]).parent
        backup_databases = {"knowledge": knowledge_database, "documents": document_db}
        if self.request_metrics is not None:
            backup_databases["metrics"] = self.request_metrics.database
        if self.topic_memory_service is not None:
            backup_databases["conversations"] = self.topic_memory_service.database
        self.backups = BackupService(
            data_root / "Backups",
            databases=backup_databases,
            folders={
                "Memory": Path(self.config["memory_path"]),
                "Sessions": Path(self.config.get("session_path") or data_root / "Sessions"),
                "Configuration": data_root / "Configuration",
                "Audit": audit_folder,
            },
            keep=int((self.config.get("backups") or {}).get("keep", DEFAULT_KEEP)) if isinstance(self.config.get("backups"), dict) else DEFAULT_KEEP,
        )
        scanner = DocumentScanner(
            config=document_config,
            catalog=document_catalog,
            extractors=[
                TextExtractor(),
                CsvExtractor(),
                DocxExtractor(),
                ExcelExtractor(),
                EmlExtractor(),
                PdfExtractor(ocr=self._build_ocr()),
            ],
        )
        self.creations = CreationStore(Path(self.config["memory_path"]).parent / "Creations", indexer=scanner.index_file)
        self.keep_handler = KeepCommandHandler(self.creations, self.session_manager, output=self._sink)
        parser = FileSearchQueryParser(QueryParserConfig(default_roots=document_config.root_paths()))
        self.document_embeddings = DocumentEmbeddingIndex(document_db, self.model_router, DocumentEmbeddingConfig.from_config(self.config))
        document_search_service = DocumentSearchService(document_catalog, parser, embeddings=self.document_embeddings)
        watch_cfg = document_cfg.get("watch", {}) if isinstance(document_cfg.get("watch"), dict) else {}
        self.document_watch: DocumentWatchService | None = None
        if bool(watch_cfg.get("enabled", True)) and DocumentWatchService.available():
            self.document_watch = DocumentWatchService(
                scanner,
                debounce_seconds=float(watch_cfg.get("debounce_seconds", 2.0)),
                rescan_interval_hours=float(watch_cfg.get("rescan_interval_hours", 24.0)),
            )
            try:
                self.document_watch.start()
            except (OSError, ValueError, RuntimeError, TypeError) as error:
                logger.warning("Document change watching could not start", error=str(error))
                self.document_watch = None
        self.index_handler: CommandHandler = IndexCommandHandler(
            scanner,
            document_catalog,
            config_path=self.config_loader.config_path,
            output=self._sink,
            prompt_provider=self._prompt,
            watch_service=self.document_watch,
        )
        search_context = SearchResultContext(ttl_minutes=30)
        self.search_handler = SearchCommandHandler(document_search_service, search_context=search_context, output=self._sink)

        self.permissions = PermissionPolicy.from_config(
            self.config.get("permissions"),
            default_allowed_paths=[],
            audit=self.audit_stream,
        )
        self.changes = ChangeLedger(Path(self.config["memory_path"]).parent / "Backups" / "undo", audit=self.audit_stream)
        self.context_service = build_context_service(self.config)
        self.camera_service = CameraService.from_config(self.config, self.secrets)
        self.nas_service = NasService.from_config(self.config, self.secrets)
        self.voice = VoiceService.from_config(self.config)
        self.voice.warm_up()
        code_cfg =self.config.get("code", {}) if isinstance(self.config.get("code"), dict) else {}
        self.code_service = CodeService(
            document_config.root_paths(),
            cache_dir=Path(self.config["memory_path"]).parent / "Index" / "al_symbols",
            context_service=self.context_service,
            alc_path=code_cfg.get("alc_path") or None,
        )
        self.project_service.ledger = self.changes
        self.project_service.context_service = self.context_service
        self.project_service.code_service = self.code_service
        action_layer = build_action_layer(
            self.config,
            catalog=document_catalog,
            context_service=self.context_service,
            code_service=self.code_service,
            project_service=self.project_service,
            active_project_id=lambda: self.state.get("active_project_id") if isinstance(getattr(self, "state", None), dict) else None,
            knowledge=self.knowledge,
            cameras=self.camera_service,
            nas=self.nas_service,
            model_router=self.model_router,
            captures_dir=Path(self.config["memory_path"]).parent / "Captures",
            session_repository=self.session_repository,
            creations=self.creations,
            audit_folder=self.config.get("action_audit_path") or Path(__file__).resolve().parents[1] / "audit",
            permissions=self.permissions,
            ledger=self.changes,
            config_path=self.config_loader.config_path,
            memory_path=Path(self.config["memory_path"]),
            scanner=scanner,
            document_config=document_config,
        )
        self.tool_registry = action_layer.tool_registry
        action_registry = action_layer.action_registry
        self.page_fetcher = action_layer.page_fetcher
        action_audit = action_layer.audit
        self.action_executor = action_layer.executor
        self.application_catalog = ApplicationCatalog()
        document_roots = document_config.root_paths()

        def _find_known_folders(name: str) -> list[KnownFolder]:
            candidates = vscode_folders() + root_subfolders(document_roots)
            return find_folders(name, candidates)

        self.action_handler = ActionCommandHandler(
            self.action_executor,
            action_audit,
            search_context,
            output=self._sink,
            prompt_provider=self._prompt,
            application_catalog=self.application_catalog,
            folder_finder=_find_known_folders,
        )
        conversation_synonyms = ConversationSynonymStore(self.config["memory_path"].parent / "Configuration" / "conversation_synonyms.json")
        self.pending_action_manager = PendingActionManager(
            self.action_executor,
            synonyms=conversation_synonyms,
            phrase_log_path=Path(self.config["audit_path"] or self.config["memory_path"].parent / "Audit") / "conversation_phrases.jsonl",
            output=self._sink,
        )
        intent_example_store = IntentExampleStore(self.config_loader.config_path.parent / "intent_examples.json")
        self.intent_router = IntentRouter(
            llm_client=self.ollama_client,
            index_handler=self.index_handler,
            memory_handler=self.memory_handler,
            action_executor=self.action_executor,
            example_store=intent_example_store,
            conversation_synonyms=conversation_synonyms,
            output=self._sink,
            tool_registry=self.tool_registry,
        )
        self._register_capability_tools()
        self.tool_auditor = ToolAuditor(self.audit_stream, self.tool_registry)
        self.coordinator.attach_tools(
            tool_registry=self.tool_registry,
            action_executor=self.action_executor,
            example_store=intent_example_store,
            checkpoint_path=Path(self.config.get("session_path") or Path(self.config["memory_path"]).parent / "Sessions") / "agent_checkpoints.db",
            tool_auditor=self.tool_auditor,
            permissions=self.permissions,
        )
        self.mcp_manager = McpManager(
            load_server_configs(self.config.get("mcp_servers") if isinstance(self.config, dict) else None),
            action_registry,
            on_event=lambda message: logger.warning(message),
        )
        self.mcp_manager.start(background=True)
        self.tools_handler = ToolsCommandHandler(self.tool_registry, self.mcp_manager, output=self._sink)
        self.latency_budget = LatencyBudget.from_config(self.config)
        self.models_handler = ModelsCommandHandler(self.model_router, self.request_metrics, output=self._sink, budget=self.latency_budget)
        self.uncensored_handler = UncensoredCommandHandler(self.model_router, output=self._sink)
        self.voice_handler = VoiceCommandHandler(self.voice, output=self._sink)
        self.principles = PrincipleService(self.knowledge.records)
        self.learning = LearningLoop(self.knowledge, request_id=lambda: getattr(self, "last_request_id", None))
        self.principles_handler = PrinciplesCommandHandler(self.principles, output=self._sink, actor=str(self.config.get("assistant_user", "user")))
        self.eval_handler = EvalCommandHandler(
            Path(self.config["memory_path"]).parent / "Evaluation",
            output=self._sink,
            pipeline=getattr(self.coordinator, "request_pipeline", None),
            retriever=self.knowledge_retriever,
            knowledge=self.knowledge,
        )
        self.corrections_handler = CorrectionsCommandHandler(
            self.knowledge,
            last_request_id=lambda: getattr(self, "last_request_id", None),
            last_user_message=lambda: getattr(self, "_last_user_message", ""),
            last_answer=lambda: getattr(getattr(self, "_last_coordinator_turn", None), "text", "") or "",
            output=self._sink,
            principles=self.principles,
        )
        self.permissions_handler = PermissionsCommandHandler(
            self.permissions, self.secrets, audit=self.audit_stream, output=self._sink
        )
        self.workflows = WorkflowService(
            Path(self.config["memory_path"]).parent / "Workflows",
            WorkflowRunner(
                agent_invoker(self.coordinator, self.action_executor),
                preview=executor_previewer(self.action_executor),
                confirm=executor_confirmer(self.action_executor),
                tool_version=self._tool_version,
            ),
            tool_version=self._tool_version,
            audit=self.audit_stream,
            notify=self._notify_workflow,
        )
        market_root = Path(self.config["memory_path"]).parent / "Market"
        holdings_file = Path(self.config["memory_path"]).parent / "Configuration" / "holdings.json"
        self.market_research = build_market_research(market_root, self.secrets, search_client_from(self.config), holdings_file)
        self.market_handler = MarketCommandHandler(self.market_research, output=self._sink)
        self.watchers = self._build_watchers()
        self.watchers.listeners.append(self.workflows.watcher_listener())
        self.workflows.sync_schedules(self.schedules)
        self.watch_handler = WatchCommandHandler(self.watchers, output=self._sink)
        self.workflow_handler = WorkflowCommandHandler(self.workflows, output=self._sink)
        self.schedule_handler = ScheduleCommandHandler(self.schedules, output=self._sink)
        self.action_executor.registry.register(MarketRunAction(self.market_research))
        self.backup_handler = BackupCommandHandler(self.backups, output=self._sink)
        self.changes_handler = ChangesCommandHandler(self.changes, output=self._sink, on_undo=self.learning.note_undo)
        self.stop_handler = StopCommandHandler(self.halt, self.release, output=self._sink)
        self.context_handler = ContextCommandHandler(self.context_service, output=self._sink)
        self.coordinator.context_provider = self._screen_prompt
        self.coordinator.on_tool_event = self._on_tool_event
        self.coordinator.principles_provider = self.principles.active_lines
        self.context_service.start()
        self.why_handler = WhyCommandHandler(
            log_file=log_dir_for(self.config) / LOG_FILE_NAME,
            trace_file=getattr(getattr(self.coordinator, "trace_logger", None), "path", None),
            metrics=self.request_metrics,
            action_audit=action_audit,
            audit_stream=self.tool_auditor.stream,
            last_request_id=lambda: getattr(self, "last_request_id", None),
            output=self._sink,
        )
        threading.Thread(target=self._report_model_route_warnings, name="model-route-check", daemon=True).start()
        self._embedding_stop = threading.Event()
        self._embedding_thread = threading.Thread(target=self._embedding_catch_up, name="embeddings", daemon=True)
        self._embedding_thread.start()

        active_session = self.session_manager.get_active_session()
        active_project_id = active_session.project_id if active_session is not None else None
        self.state = {
            "assistant_name": self.config["assistant_name"],
            "active_project_id": active_project_id,
            "store": self.store,
            "writer": self.writer,
            "session_manager": self.session_manager,
        }

        self.startup_messages = [
            IrisMessage(MessageRole.SYSTEM, "Assistant memory loaded."),
            IrisMessage(MessageRole.SYSTEM, f"Configured Ollama model: {self.config['model']}"),
            IrisMessage(MessageRole.SYSTEM, f"Ollama endpoint: {self.config['llm_server']}"),
        ]
        attached = getattr(self, "attached_host", None)
        if attached is not None and attached.get("host") == HOST_SERVICE:
            watching = (attached.get("watchers") or {}).get("defined", 0)
            scheduled = (attached.get("schedules") or {}).get("defined", 0)
            self.startup_messages.append(
                IrisMessage(
                    MessageRole.SYSTEM,
                    f"The Iris service is running ({watching} watchers, {scheduled} scheduled jobs); this window is a client of it.",
                )
            )
        self.startup_messages.extend(self._market_failure_notices())
        self.startup_actions = command_suggestions(PROFILE_BUTTONS) if getattr(self, "market_research", None) is not None else []
        self.startup_messages.append(IrisMessage(MessageRole.SYSTEM, "Iris is ready."))
        self.initialized = True
        if self.event_handler is not None:
            for message in self.startup_messages:
                self.event_handler(IrisEvent(status=IrisStatus.READY, message=message))

    def process_message(
        self,
        text: str,
        cancel_event: threading.Event | None = None,
        event_handler: EventHandler | None = None,
        prompt_provider: Callable[[PromptRequest | str], str] | None = None,
        channel: str = "text",
    ) -> IrisResponse:
        if not self.initialized:
            raise RuntimeError("IrisApplication is not initialized")

        self.input_channel = channel
        self.coordinator.input_channel = channel
        self._active_event_handler = event_handler if event_handler is not None else self.event_handler
        self._active_prompt_provider = prompt_provider if prompt_provider is not None else self.prompt_provider
        self._streamed_message_counts = {}
        self._conversation_override_message = None
        self._detail_type_override = None
        self._detail_content_override = None
        self._detail_title_override = None
        self._detail_metadata_override = {}
        self._detail_actions_override = []
        self._active_slash_command = None

        stripped = text.strip()
        self._last_user_message = stripped
        if not stripped:
            return IrisResponse(messages=[], status=IrisStatus.COMPLETE, conversation=ConversationContent(message=""))
        if cancel_event is not None and cancel_event.is_set():
            cancelled_message = IrisMessage(MessageRole.SYSTEM, "Request cancelled.")
            return IrisResponse(
                messages=[cancelled_message],
                status=IrisStatus.CANCELLED,
                conversation=ConversationContent(message=cancelled_message.text),
                details=DetailContent(type="error", title="Cancelled", summary=cancelled_message.text, items=[{"role": cancelled_message.role.value, "text": cancelled_message.text}]),
                metadata={"cancelled": True},
            )

        self._response_messages = [IrisMessage(MessageRole.USER, stripped)]
        status = self._status_for_input(stripped)
        self._current_status = status
        self._emit_event(status)
        self.last_request_id = bind_request()
        self._turn_started = time.perf_counter()
        self._turn_route = "coordinator"

        if stripped.lower() in {"exit", "quit"}:
            self._note_session_state()
            self.session_handler.handle("/session close", self.state)
            return IrisResponse(
                messages=self._response_messages,
                status=IrisStatus.COMPLETE,
                response_type="session",
                conversation=self._build_conversation_content(self._response_messages, response_type="session"),
                details=DetailContent(
                    type="command_output",
                    title="Session closed",
                    summary="Iris closed the current session.",
                    items=[{"role": message.role.value, "text": message.text} for message in self._response_messages if message.role != MessageRole.USER],
                    metadata={"close_application": True},
                ),
                metadata={"close_application": True},
            )

        self.state["cancel_event"] = cancel_event

        try:
            awaiting_method = getattr(getattr(self, "coordinator", None), "awaiting_confirmation", None)
            awaiting = awaiting_method() if callable(awaiting_method) else None
            if awaiting is not None:
                mapped = self.pending_action_manager._resolve_pending_response(stripped)
                if mapped in {"confirm", "cancel"}:
                    self._turn_route = "confirmation"
                    turn = self.coordinator.resume_confirmation(mapped == "confirm", on_delta=self._emit_delta if self._active_event_handler is not None else None)
                    if turn is not None:
                        self._emit_message(MessageRole.ASSISTANT, turn.text)
                        return self._build_response(IrisStatus.COMPLETE, cancel_event)
                elif not self.pending_action_manager._looks_like_modification(stripped):
                    self._emit_message(
                        MessageRole.CONFIRMATION,
                        "You still have an action awaiting confirmation:\n\n"
                        f"{awaiting.get('summary') or awaiting.get('message') or 'An action is awaiting confirmation.'}\n\n"
                        "Reply naturally to confirm or cancel, or tell me what to change.",
                    )
                    return self._build_response(IrisStatus.AWAITING_CONFIRMATION, cancel_event)
                else:
                    self.coordinator.resume_confirmation(False)
            if self.pending_action_manager.handle(stripped):
                return self._build_response(status, cancel_event)
            if stripped == "/conversations":
                stripped = "/session list"
            if stripped == "/new":
                stripped = "/session new"
            if stripped.lower().startswith("/resume "):
                stripped = "/session resume " + stripped.split(maxsplit=1)[1]
            if self._handle_slash_command(self.save_handler, stripped, status, command_prefixes=("/save",)):
                return self._build_response(status, cancel_event)
            if self._handle_slash_command(self.keep_handler, stripped, status, command_prefixes=("/keep",)):
                return self._build_response(status, cancel_event)
            if self._handle_slash_command(self.session_handler, stripped, status, command_prefixes=("/session",)):
                return self._build_response(status, cancel_event)
            if self._handle_slash_command(self.topic_handler, stripped, status, command_prefixes=("/topic",)):
                return self._build_response(status, cancel_event)
            if self._handle_slash_command(self.proposal_handler, stripped, status, command_prefixes=("/proposal",)):
                return self._build_response(status, cancel_event)
            if self._handle_slash_command(self.memory_handler, stripped, status, command_prefixes=("/memory",)):
                return self._build_response(status, cancel_event)
            if self._handle_slash_command(self.knowledge_handler, stripped, status, command_prefixes=("/knowledge",)):
                return self._build_response(status, cancel_event)
            if self._handle_slash_command(self.tools_handler, stripped, status, command_prefixes=("/tools",)):
                return self._build_response(status, cancel_event)
            if self._handle_slash_command(self.models_handler, stripped, status, command_prefixes=("/models",)):
                return self._build_response(status, cancel_event)
            if self._handle_slash_command(self.uncensored_handler, stripped, status, command_prefixes=("/uncensored",)):
                return self._build_response(status, cancel_event)
            if self._handle_slash_command(self.voice_handler, stripped, status, command_prefixes=("/voice",)):
                return self._build_response(status, cancel_event)
            if self._handle_slash_command(self.why_handler, stripped, status, command_prefixes=("/why",)):
                return self._build_response(status, cancel_event)
            if self._handle_slash_command(self.watch_handler, stripped, status, command_prefixes=("/watch",)):
                return self._build_response(status, cancel_event)
            if self._handle_slash_command(
                self.permissions_handler, stripped, status, command_prefixes=("/permissions", "/secrets")
            ):
                return self._build_response(status, cancel_event)
            if self._handle_slash_command(self.schedule_handler, stripped, status, command_prefixes=("/schedule",)):
                return self._build_response(status, cancel_event)
            if self._handle_slash_command(self.market_handler, stripped, status, command_prefixes=("/market",)):
                return self._build_response(status, cancel_event)
            if self._handle_slash_command(self.backup_handler, stripped, status, command_prefixes=("/backup",)):
                return self._build_response(status, cancel_event)
            if self._handle_slash_command(self.changes_handler, stripped, status, command_prefixes=("/changes", "/undo")):
                return self._build_response(status, cancel_event)
            if self._handle_slash_command(self.stop_handler, stripped, status, command_prefixes=("/stop", "/halt", "/resume")):
                return self._build_response(status, cancel_event)
            if self._handle_slash_command(self.context_handler, stripped, status, command_prefixes=("/context",)):
                return self._build_response(status, cancel_event)
            if self._handle_slash_command(self.workflow_handler, stripped, status, command_prefixes=("/workflow", "/workflows")):
                return self._build_response(status, cancel_event)
            if self._handle_slash_command(self.corrections_handler, stripped, status, command_prefixes=("/correct", "/corrections")):
                return self._build_response(status, cancel_event)
            if self._handle_slash_command(self.principles_handler, stripped, status, command_prefixes=("/principles",)):
                return self._build_response(status, cancel_event)
            if self._handle_slash_command(self.eval_handler, stripped, status, command_prefixes=("/eval",)):
                return self._build_response(status, cancel_event)
            if self._handle_slash_command(self.index_handler, stripped, IrisStatus.INDEXING, command_prefixes=("/index",)):
                return self._build_response(IrisStatus.INDEXING, cancel_event)
            if self._handle_slash_command(self.search_handler, stripped, IrisStatus.SEARCHING, command_prefixes=("/search", "/file")):
                return self._build_response(IrisStatus.SEARCHING, cancel_event)
            if self._handle_slash_command(
                self.action_handler,
                stripped,
                status,
                command_prefixes=(
                    "/confirm",
                    "/cancel",
                    "/open ",
                    "/show ",
                    "/folder ",
                    "/open-folder ",
                    "/copy path ",
                    "/launch ",
                    "/open-url ",
                    "/actions recent",
                ),
            ):
                return self._build_response(status, cancel_event)
            resolve_relationship = getattr(self.coordinator, "resolve_turn_relationship", None)
            relationship = resolve_relationship(stripped, cancel_event) if callable(resolve_relationship) else TurnRelationship.UNKNOWN
            if (
                relationship.continues_topic
                or self._should_route_to_topic_memory(stripped)
                or self._should_prefer_coordinator_routing(stripped)
            ):
                return self._respond_with_coordinator(stripped, cancel_event, relationship)
            if self.intent_router.handle(stripped, self.state):
                self._turn_route = "intent"
                return self._build_response(status, cancel_event)
            if self.action_handler.handle_natural_language(stripped):
                self._turn_route = "action"
                return self._build_response(status, cancel_event)
            if self.search_handler.handle_natural_language(stripped):
                self._turn_route = "search"
                return self._build_response(IrisStatus.SEARCHING, cancel_event)
            if self._handle_slash_command(self.project_handler, stripped, status, command_prefixes=("/project",)):
                return self._build_response(status, cancel_event)

            return self._respond_with_coordinator(stripped, cancel_event, relationship)
        except OllamaClientError as error:
            self._emit_message(MessageRole.ERROR, f"Assistant error: {error}")
            return self._build_response(IrisStatus.ERROR, cancel_event)
        finally:
            self._log_turn(stripped)
            self.input_channel = "text"
            self.coordinator.input_channel = "text"
            clear_request()
            self.state.pop("cancel_event", None)
            self._active_event_handler = None
            self._active_prompt_provider = None
            self._conversation_override_message = None
            self._detail_type_override = None
            self._detail_content_override = None
            self._detail_title_override = None
            self._detail_metadata_override = {}
            self._detail_actions_override = []
            self._active_slash_command = None

    def _log_turn(self, user_message: str) -> None:
        try:
            roles = self._message_role_counts()
            logger.info(
                "turn",
                route=self._turn_route,
                status=self._current_status.value,
                elapsed_ms=round((time.perf_counter() - self._turn_started) * 1000, 1),
                user_message=redact_for_log(user_message),
                replies=int(roles.get(MessageRole.ASSISTANT, 0)),
                errors=int(roles.get(MessageRole.ERROR, 0)),
            )
        except (OSError, ValueError, RuntimeError, TypeError):
            pass

    def _embedding_catch_up(self) -> None:
        indexes = [self.embedding_index, self.document_embeddings]
        interval = max(10.0, float(self.embedding_index.config.refresh_seconds))
        first = True
        while not self._embedding_stop.is_set():
            for index in indexes:
                if index.available:
                    try:
                        stored = index.index_pending()
                        if stored:
                            logger.info("embeddings", index=index.name, stored=stored, vectors=index.count())
                    except (OSError, ValueError, RuntimeError, TypeError) as error:
                        logger.warning("Embedding pass failed", index=index.name, error=str(error))
                elif first:
                    logger.info("Embedding retrieval is off", index=index.name, status=index.status())
            first = False
            if self._embedding_stop.wait(interval):
                break

    def _build_watchers(self) -> WatcherService:
        configuration = Path(self.config["memory_path"]).parent / "Configuration"
        audit = Path(self.config.get("audit_path") or Path(self.config["memory_path"]).parent / "Audit")
        notifications_cfg = self.config.get("notifications", {}) if isinstance(self.config.get("notifications"), dict) else {}
        notifiers: dict[str, Any] = {"log": LogNotifier()}
        if ToastNotifier.available():
            notifiers["toast"] = ToastNotifier(str(self.config.get("assistant_name", "Iris")))
        voice = getattr(self, "voice", None)
        if voice is not None and voice.available:
            notifiers["voice"] = SpokenNotifier(voice)
        try:
            quiet = QuietHours.parse(str(notifications_cfg.get("quiet_hours") or ""))
        except ValueError as error:
            logger.warning("Ignoring notifications.quiet_hours", error=str(error))
            quiet = QuietHours()
        register_kinds(KNOWLEDGE_KINDS)
        inbox = InboxNotifier(audit / "notifications.jsonl")
        service = WatcherService(
            configuration / "watchers.json",
            configuration / "watchers_state.json",
            notifiers,
            quiet_hours=quiet,
            inbox=inbox,
            context=WatcherContext(knowledge=self.knowledge, cameras=getattr(self, "camera_service", None)),
        )
        jobs = build_jobs(review=self.knowledge_review, backups=self.backups, workflows=self.workflows, retention=self._retention_job())
        if getattr(self, "market_research", None) is not None:
            jobs[MARKET_RESEARCH] = market_morning(self.market_research)
        self.schedules = ScheduleService(
            configuration / "schedules.json",
            configuration / "schedules_state.json",
            jobs,
            notifiers={**notifiers, "inbox": inbox},
            quiet_hours=quiet,
            audit=self.audit_stream,
        )
        ensure_default_jobs(self.schedules)
        self.attached_host = probe_host()
        if self.attached_host is not None and self.attached_host.get("host") == HOST_SERVICE:
            logger.info("iris host is running; this window is a client of it")
            return service
        if bool(notifications_cfg.get("enabled", True)):
            try:
                service.start()
            except (OSError, ValueError, RuntimeError, TypeError) as error:
                logger.warning("Watchers could not start", error=str(error))
            try:
                self.schedules.start()
            except (OSError, ValueError, RuntimeError, TypeError) as error:
                logger.warning("Scheduled jobs could not start", error=str(error))
        return service

    def _market_failure_notices(self) -> list[IrisMessage]:
        schedules = getattr(self, "schedules", None)
        research = getattr(self, "market_research", None)
        if schedules is None or research is None:
            return []
        notices = []
        for definition in schedules.definitions():
            if definition.job != MARKET_RESEARCH:
                continue
            state = schedules.state(definition.id)
            if state is None or not state.last_error or not state.last_run:
                continue
            if not research.store.claim_notice(state.last_run):
                continue
            try:
                when = datetime.fromisoformat(state.last_run).astimezone().strftime("%a %b %d at %I:%M %p")
            except ValueError:
                when = state.last_run
            notices.append(IrisMessage(MessageRole.ERROR, f"The scheduled market refresh on {when} failed: {state.last_error}"))
        return notices

    def _screen_prompt(self) -> str:
        parts = [self.context_service.prompt_line()]
        code_service = getattr(self, "code_service", None)
        if code_service is not None:
            try:
                parts.append(code_service.prompt_line())
            except (OSError, ValueError, RuntimeError, TypeError) as error:
                logger.debug("Code context unavailable: %s", error)
        projects = getattr(self, "project_service", None)
        state = getattr(self, "state", None)
        if projects is not None and isinstance(state, dict) and not state.get("active_project_id"):
            try:
                inferred, reason = projects.infer()
            except (OSError, ValueError, RuntimeError, TypeError) as error:
                inferred, reason = None, str(error)
            if inferred is not None:
                parts.append(f"- Likely project (not switched to; /project use adopts it): {inferred.get('name')}, because {reason}")
        return "\n".join(part for part in parts if part)

    def health(self) -> dict[str, Any]:
        report = health_report(self, host=HOST_DESKTOP)
        report["halted"] = bool(getattr(self.permissions, "halted", False))
        return report

    def halt(self) -> list[str]:
        halted: list[str] = []
        executor = getattr(self, "action_executor", None)
        if executor is not None and callable(getattr(executor, "has_pending_confirmation", None)) and executor.has_pending_confirmation():
            executor.cancel_pending()
            halted.append("the pending confirmation")
        cancel_event = self.state.get("cancel_event") if isinstance(getattr(self, "state", None), dict) else None
        if isinstance(cancel_event, threading.Event) and not cancel_event.is_set():
            cancel_event.set()
            halted.append("the running request")
        if not self.watchers.paused:
            self.watchers.pause()
            halted.append("watchers")
        if not self.schedules.paused:
            self.schedules.pause()
            halted.append("scheduled jobs")
        if not self.permissions.halted:
            self.permissions.halt("Iris is stopped")
            halted.append("tools")
        workflows = getattr(self, "workflows", None)
        if workflows is not None and not workflows.halted:
            workflows.halted = True
            halted.append("workflows")
        remote = self._control_host("stop")
        if remote:
            halted.append(f"the Iris service ({', '.join(remote)})")
        logger.warning("iris halted", halted=halted)
        return halted

    def release(self) -> list[str]:
        released: list[str] = []
        if self.watchers.paused:
            self.watchers.resume()
            released.append("watchers")
        if self.schedules.paused:
            self.schedules.resume()
            released.append("scheduled jobs")
        if self.permissions.halted:
            self.permissions.release()
            released.append("tools")
        workflows = getattr(self, "workflows", None)
        if workflows is not None and workflows.halted:
            workflows.halted = False
            released.append("workflows")
        remote = self._control_host("resume")
        if remote:
            released.append(f"the Iris service ({', '.join(remote)})")
        logger.info("iris released", released=released)
        return released

    def _tool_version(self, name: str) -> str | None:
        definition = self.tool_registry.get(name) if getattr(self, "tool_registry", None) is not None else None
        return definition.version if definition is not None else None

    def _notify_workflow(self, run: Any) -> None:
        inbox = getattr(getattr(self, "watchers", None), "inbox", None)
        if inbox is None:
            return
        inbox.send(
            Notification(
                watcher_id=run.workflow_id,
                title=f"Workflow {run.workflow_name}: {run.status}",
                body=run.note or run.summary,
                kind="workflow",
                created_at=run.finished_at or run.started_at,
            )
        )

    def _control_host(self, verb: str) -> list[str]:
        attached = getattr(self, "attached_host", None)
        if not attached or attached.get("host") != HOST_SERVICE:
            return []
        http = attached.get("http") if isinstance(attached.get("http"), dict) else {}
        host = str(http.get("host") or DEFAULT_HOST)
        port = int(http.get("port") or DEFAULT_PORT)
        token = self.secrets.get(f"{SECRET_PREFIX}desktop") if getattr(self, "secrets", None) is not None else None
        headers = {TOKEN_HEADER: token} if token else {}
        request = urllib.request.Request(f"http://{host}:{port}/control/{verb}", method="POST", headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=3.0) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, ValueError) as error:
            logger.warning("could not reach the iris service", verb=verb, error=str(error))
            return [f"unreachable: {error}"]
        watchers = (payload.get("watchers") or {}).get("defined", 0)
        schedules = (payload.get("schedules") or {}).get("defined", 0)
        return [f"{watchers} watchers", f"{schedules} jobs"]

    def _build_ocr(self) -> OcrService | None:
        readers: list[Any] = []
        if WindowsOcr.available():
            readers.append(WindowsOcr())
        readers.append(VisionOcr(self.model_router))
        service = OcrService(readers)
        return service if service.available else None

    def _report_model_route_warnings(self) -> None:
        try:
            for warning in self.model_router.check_routes():
                logger.warning("Model routes: %s", warning)
        except (OSError, ValueError, RuntimeError, TypeError) as error:
            logger.warning("Model route check failed: %s", error)

    def _register_capability_tools(self) -> None:
        router = getattr(self.coordinator, "general_knowledge_router", None)
        if router is None:
            return
        for provider in getattr(router, "providers", []):
            definition = provider.definition() if hasattr(provider, "definition") else None
            if definition is None or definition.name in self.tool_registry:
                continue
            self.tool_registry.register(
                ToolDefinition(
                    name=definition.name,
                    description=definition.description,
                    parameters=dict(definition.request_schema),
                    permission=PermissionLevel.READ,
                    kind=ToolKind.CAPABILITY,
                    expose_to_model=False,
                    outbound=True,
                    source="knowledge",
                    handler=provider,
                )
            )

    def _name_topic_with_model(self, system_prompt: str, prompt: str) -> str:
        return self.ollama_client.generate(system_prompt, prompt, task="topic_name")

    def _shutdown_lock_timeout(self) -> float:
        return float(self.config.get("llm_timeout_seconds", 180) or 180) + 30.0

    def _wait_for_previous_shutdown(self) -> None:
        lock_path = Path(self.config["memory_path"]).parent / "iris.lock"
        lock = InstanceLock(lock_path)
        self.instance_lock = lock

        def _on_wait(remaining: float) -> None:
            handler = self.startup_status_handler
            if handler is not None:
                handler(f"Waiting for the previous Iris to finish saving ({int(remaining)}s)")

        if lock.acquire(timeout=self._shutdown_lock_timeout(), on_wait=_on_wait, cancel=self.startup_cancel):
            lock.release()

    def shutdown(self) -> None:
        if not self.initialized:
            return
        lock = self.instance_lock
        if lock is not None:
            lock.acquire(timeout=self._shutdown_lock_timeout())
        try:
            self._note_session_state()
            self._stop_background_services()
            self.session_handler.handle("/session close", self.state)
        except (OSError, ValueError, RuntimeError, TypeError) as error:
            logger.warning("Shutdown step failed", error=str(error))
        finally:
            self.initialized = False
            self._release_instance_lock()

    def _release_instance_lock(self) -> None:
        lock = self.instance_lock
        self.instance_lock = None
        if lock is not None:
            lock.release()

    def _stop_background_services(self) -> None:
        voice = getattr(self, "voice", None)
        if voice is not None:
            voice.shutdown()
        stop = getattr(self, "_embedding_stop", None)
        if stop is not None:
            stop.set()
        embedding_thread = getattr(self, "_embedding_thread", None)
        if embedding_thread is not None and embedding_thread.is_alive():
            embedding_thread.join(timeout=5.0)
        context_service = getattr(self, "context_service", None)
        if context_service is not None:
            try:
                context_service.stop()
            except (OSError, ValueError, RuntimeError, TypeError):
                pass
        watchers = getattr(self, "watchers", None)
        if watchers is not None:
            try:
                watchers.stop()
            except (OSError, ValueError, RuntimeError, TypeError):
                pass
        schedules = getattr(self, "schedules", None)
        if schedules is not None:
            try:
                schedules.stop()
            except (OSError, ValueError, RuntimeError, TypeError):
                pass
        document_watch = getattr(self, "document_watch", None)
        if document_watch is not None:
            try:
                document_watch.stop()
            except (OSError, ValueError, RuntimeError, TypeError):
                pass
        mcp_manager = getattr(self, "mcp_manager", None)
        if mcp_manager is not None:
            try:
                mcp_manager.stop()
            except (OSError, ValueError, RuntimeError, TypeError):
                pass

    def _status_for_input(self, user_input: str) -> IrisStatus:
        lowered = user_input.lower()
        if lowered.startswith("/index"):
            return IrisStatus.INDEXING
        if lowered.startswith("/search") or lowered.startswith("/file"):
            return IrisStatus.SEARCHING
        return IrisStatus.THINKING

    def _handle_slash_command(
        self,
        handler: CommandHandler,
        user_input: str,
        status: IrisStatus,
        *,
        command_prefixes: tuple[str, ...],
    ) -> bool:
        if not user_input.startswith("/"):
            return False
        lowered = user_input.lower()
        if not any(lowered.startswith(prefix) for prefix in command_prefixes):
            return False

        role_counts_before = self._message_role_counts()
        command_name = self._command_name(user_input)
        self._emit_message(MessageRole.SYSTEM, f"{command_name} started.", status=status)
        handled = handler.handle(user_input, self.state)
        if not handled:
            return False

        self._turn_route = f"command:{command_name}"
        role_counts_after = self._message_role_counts()
        error_delta = role_counts_after.get(MessageRole.ERROR, 0) - role_counts_before.get(MessageRole.ERROR, 0)
        failed = bool(self.state.pop("command_failed", False))
        if failed:
            completion_text = f"{command_name} failed."
        elif error_delta > 0:
            completion_text = f"{command_name} completed with errors."
        else:
            completion_text = f"{command_name} complete."
        self._emit_message(MessageRole.SYSTEM, completion_text, status=IrisStatus.COMPLETE)

        self._active_slash_command = user_input
        self._conversation_override_message = str(self.state.pop("command_conversation", "") or completion_text)
        self._detail_type_override = "command_output"
        self._detail_title_override = f"{command_name} details"
        self._detail_metadata_override["command"] = user_input
        command_detail = self.state.pop("command_detail", None)
        if isinstance(command_detail, dict) and str(command_detail.get("content", "")).strip():
            self._detail_type_override = str(command_detail.get("type") or "markdown")
            self._detail_title_override = str(command_detail.get("title") or self._detail_title_override)
            self._detail_content_override = str(command_detail["content"])
        command_actions = self.state.pop("command_actions", None)
        if isinstance(command_actions, list):
            self._detail_actions_override = command_suggestions(command_actions)
        return True

    def _message_role_counts(self) -> dict[MessageRole, int]:
        counts: dict[MessageRole, int] = {}
        for message in self._response_messages:
            counts[message.role] = counts.get(message.role, 0) + 1
        return counts

    def _command_name(self, user_input: str) -> str:
        stripped = user_input.strip()
        token = stripped.split()[0] if stripped else ""
        if token.startswith("/"):
            token = token[1:]
        token = token.replace("_", " ").strip()
        if not token:
            return "Command"
        return " ".join(part.capitalize() for part in token.split())

    def _should_route_to_topic_memory(self, user_input: str) -> bool:
        text = (user_input or "").strip()
        if not text or text.startswith("/"):
            return False
        if self.topic_memory_service is None or not self.topic_memory_service.config.enabled:
            return False
        lowered = text.lower()
        mutation_markers = (
            "remove ",
            "reject ",
            "do not want ",
            "don't want ",
            "only keep",
            "exclude ",
            "restore ",
            "put back",
        )
        if not any(marker in lowered for marker in mutation_markers):
            return False
        admin_markers = (
            "web shortcut",
            "document root",
            "config",
            "application",
            "profile",
            "setting",
            "index",
        )
        if any(marker in lowered for marker in admin_markers):
            return False
        return True

    def _should_prefer_coordinator_routing(self, user_input: str) -> bool:
        text = (user_input or "").strip()
        if not text or text.startswith("/"):
            return False

        request_pipeline = getattr(self.coordinator, "request_pipeline", None)
        if request_pipeline is None or not hasattr(request_pipeline, "build_request"):
            return False

        session = getattr(self.coordinator, "session", None)
        state = {
            "project_id": self.state.get("active_project_id"),
            "session": session,
        }
        try:
            request = request_pipeline.build_request(text, state=state)
        except (RuntimeError, OSError, ValueError, TypeError, AssertionError):
            return False

        intent = str(getattr(request, "intent", "")).strip().lower()
        requires_tool = bool(getattr(request, "requires_tool", False))
        if not requires_tool:
            return False
        return intent in {"find_files", "read_file", "count_files", "select_pending_result"}

    def _on_tool_event(self, event: dict[str, Any]) -> None:
        learning = getattr(self, "learning", None)
        if learning is not None:
            noted = learning.note_tool_event(event)
            if noted is not None:
                self._emit_message(MessageRole.SYSTEM, f"Noted for later: {noted.content}")
        if self._active_event_handler is None:
            return
        self._emit_message(MessageRole.PROGRESS, describe_tool_event(event), IrisStatus.THINKING)

    def _emit_delta(self, text: str) -> None:
        if self._active_event_handler is not None and text:
            self._active_event_handler(IrisEvent(status=IrisStatus.THINKING, delta=text))

    def _capture_creation(self, user_message: str, turn: Any) -> str:
        response_text = str(getattr(turn, "text", "") or "")
        creations = getattr(self, "creations", None)
        if creations is None or getattr(turn, "awaiting_confirmation", False):
            return response_text
        try:
            creation = creations.capture(
                user_message=user_message,
                response=response_text,
                session_id=self._active_session_id(),
                selected_tool=getattr(turn, "selected_tool", None),
            )
        except (OSError, ValueError, RuntimeError, TypeError) as error:
            logger.warning("Creation capture failed", error=str(error))
            return response_text
        if creation is None:
            return response_text
        return f"{response_text.rstrip()}\n\nSaved to {creation.path}"

    def _respond_with_coordinator(
        self, stripped: str, cancel_event: threading.Event | None, relationship: TurnRelationship
    ) -> IrisResponse:
        turn = self.coordinator.respond_detailed(
            stripped,
            project_id=self.state.get("active_project_id"),
            on_delta=self._emit_delta if self._active_event_handler is not None else None,
            cancel_event=cancel_event,
            relationship=relationship,
        )
        self._last_coordinator_turn = turn
        response_text = self._capture_creation(stripped, turn)
        self._detail_type_override = "markdown"
        self._detail_content_override = response_text
        self._detail_title_override = self._derive_detail_title(stripped)
        if turn.relationship.continues_topic:
            self._detail_title_override = turn.topic_title or self._active_topic_title or "Supporting details"
        self._detail_metadata_override = {"render_operation": "replace_section"}
        general_knowledge = turn.general_knowledge
        if general_knowledge:
            detail_type = str(general_knowledge.get("detail_type", "")).strip()
            detail_title = str(general_knowledge.get("detail_title", "")).strip()
            detail_content = general_knowledge.get("detail_content")
            metadata = general_knowledge.get("metadata") if isinstance(general_knowledge.get("metadata"), dict) else {}
            if detail_type:
                self._detail_type_override = detail_type
            if detail_title:
                self._detail_title_override = detail_title
            if isinstance(detail_content, str) and detail_content.strip():
                self._detail_content_override = detail_content
            self._detail_metadata_override.update(metadata)
            facts_detail = self._render_capability_details_from_facts(self._detail_metadata_override)
            if facts_detail:
                self._detail_content_override = facts_detail
        typed_results = from_json_list(getattr(turn, "results", None) or [])
        if typed_results:
            detail = to_detail(typed_results, title=self._detail_title_override)
            self._detail_type_override = detail.type
            self._detail_content_override = detail.content
            if detail.title:
                self._detail_title_override = detail.title
            self._detail_metadata_override.update(detail.metadata)
        file_operations_payload = turn.file_operations
        if file_operations_payload:
            self._detail_metadata_override["file_operations"] = file_operations_payload
            if self._detail_type_override in {None, "text", "markdown"}:
                self._detail_type_override = "search_results"
            if not self._detail_title_override:
                self._detail_title_override = "File search results"
        actions_method = getattr(self.coordinator, "suggest_follow_up_actions", None)
        if (
            callable(actions_method)
            and not (cancel_event is not None and cancel_event.is_set())
            and self._follow_up_actions_allowed(response_text)
        ):
            try:
                generated_actions = actions_method(
                    user_message=stripped,
                    detailed_response=response_text,
                    topic_title=self._active_topic_title,
                )
            except (RuntimeError, OSError, ValueError, TypeError, AssertionError):
                generated_actions = []
            if isinstance(generated_actions, list):
                self._detail_actions_override = [action for action in generated_actions if isinstance(action, ActionSuggestion)]
        summarize_method = getattr(self.coordinator, "summarize_for_chat", None)
        if callable(summarize_method) and not (cancel_event is not None and cancel_event.is_set()):
            try:
                conversation_text = str(
                    summarize_method(
                        user_message=stripped,
                        detailed_response=response_text,
                        project_id=self.state.get("active_project_id"),
                    )
                ).strip()
            except (RuntimeError, OSError, ValueError, TypeError, AssertionError):
                conversation_text = ""
            if conversation_text:
                self._conversation_override_message = conversation_text
        self._emit_message(MessageRole.ASSISTANT, response_text)
        return self._build_response(IrisStatus.COMPLETE, cancel_event)

    def _derive_detail_title(self, user_message: str) -> str:
        title = self._extract_topic_title(user_message)
        if title:
            return title
        return "Supporting details"

    def _render_capability_details_from_facts(self, metadata: dict[str, Any]) -> str:
        capability = str(metadata.get("capability", "")).strip().lower()
        facts = metadata.get("facts") if isinstance(metadata.get("facts"), dict) else {}
        if not capability or not facts:
            return ""

        lines: list[str] = []
        if capability == "stocks":
            ticker = str(facts.get("ticker", "")).strip()
            price = facts.get("price")
            open_value = facts.get("open")
            change = facts.get("change")
            percent = facts.get("percent_change")
            lines.append(f"## Stock quote: {ticker or 'Unknown'}")
            if isinstance(price, (int, float)):
                lines.append(f"- Last price: ${float(price):.2f}")
            if isinstance(open_value, (int, float)):
                lines.append(f"- Open: ${float(open_value):.2f}")
            if isinstance(change, (int, float)) and isinstance(percent, (int, float)):
                lines.append(f"- Change: {float(change):+.2f} ({float(percent):+.2f}%)")
        elif capability == "news":
            topic = str(facts.get("topic", "")).strip() or "general"
            headlines = facts.get("headlines") if isinstance(facts.get("headlines"), list) else []
            lines.append(f"## Top headlines ({topic})")
            for item in headlines:
                text = str(item).strip()
                if text:
                    lines.append(f"- {text}")
        elif capability == "time":
            timezone_value = str(facts.get("timezone", "")).strip()
            date_time = str(facts.get("datetime", "")).strip()
            lines.append(f"## Current time in {timezone_value or 'selected timezone'}")
            if date_time:
                lines.append(f"- Datetime: {date_time}")
        elif capability == "lookup":
            query = str(facts.get("query", "")).strip()
            answer = str(facts.get("answer", "")).strip()
            lines.append("## Lookup")
            if query:
                lines.append(f"- Query: {query}")
            if answer:
                lines.append(f"- Result: {answer}")
        elif capability == "weather":
            location = str(facts.get("location", "")).strip()
            range_name = str(facts.get("range", "")).strip().lower() or "current"
            headline = str(facts.get("headline", "")).strip()
            detail_lines = facts.get("details") if isinstance(facts.get("details"), list) else []
            condition = str(facts.get("condition", "")).strip()
            current_temp = str(facts.get("current_temp_f", "")).strip()
            feels_like = str(facts.get("feels_like_f", "")).strip()
            rain_summary = str(facts.get("rain_summary", "")).strip()
            weather_title_map = {
                "current": "Current weather",
                "today": "Today's weather",
                "tomorrow": "Tomorrow's forecast",
                "week": "Weekly outlook",
                "weekend": "Weekend forecast",
                "next_week": "Next week forecast",
            }
            title_prefix = weather_title_map.get(range_name, "Weather")
            lines.append(f"## {title_prefix} in {location or 'Current location'}")
            if headline:
                lines.append(f"- Summary: {headline}")

            if range_name in {"current", "today"}:
                if condition:
                    lines.append(f"- Conditions: {condition}")
                if current_temp:
                    lines.append(f"- Current temperature: {current_temp}")
                if feels_like:
                    lines.append(f"- Feels like: {feels_like}")
                if rain_summary:
                    lines.append(f"- Rain outlook: {rain_summary}")
            else:
                normalized_details = [str(item).strip() for item in detail_lines if str(item).strip()]
                if normalized_details:
                    lines.append("- Forecast details:")
                    for item in normalized_details:
                        text = item.lstrip("- ").strip()
                        if text:
                            lines.append(f"  - {text}")
        else:
            return ""

        source = str(metadata.get("source", "")).strip()
        retrieved_at = str(metadata.get("retrieved_at", "")).strip()
        valid_until = str(metadata.get("valid_until", "")).strip()
        coverage = metadata.get("coverage") if isinstance(metadata.get("coverage"), dict) else {}
        coverage_summary = str(coverage.get("summary", "")).strip() if isinstance(coverage, dict) else ""
        warnings = metadata.get("warnings") if isinstance(metadata.get("warnings"), list) else []
        warning_lines = [str(item).strip() for item in warnings if str(item).strip()]

        if source or retrieved_at or valid_until or coverage_summary or warning_lines:
            lines.append("")
        if source:
            lines.append(f"Source: {source}")
        if retrieved_at:
            lines.append(f"Retrieved: {retrieved_at}")
        if valid_until:
            lines.append(f"Valid until: {valid_until}")
        if coverage_summary:
            lines.append(f"Coverage: {coverage_summary}")
        if warning_lines:
            lines.append("Warnings:")
            for item in warning_lines:
                lines.append(f"- {item}")
        return "\n".join(lines).strip()

    def _follow_up_actions_allowed(self, detailed_response: str) -> bool:
        lowered = (detailed_response or "").strip().lower()
        if not lowered:
            return False
        blockers = (
            "i do not have",
            "i don't have",
            "not available",
            "unable to",
            "could not",
            "can't",
            "cannot",
            "need more information",
            "please clarify",
        )
        return not any(marker in lowered for marker in blockers)

    def _build_response(self, base_status: IrisStatus, cancel_event: threading.Event | None = None) -> IrisResponse:
        if cancel_event is not None and cancel_event.is_set():
            base_status = IrisStatus.CANCELLED
        requires_confirmation = self.action_executor.has_pending_confirmation()
        status = IrisStatus.AWAITING_CONFIRMATION if requires_confirmation else base_status
        if status not in {IrisStatus.ERROR, IrisStatus.CANCELLED, IrisStatus.AWAITING_CONFIRMATION}:
            status = IrisStatus.COMPLETE
        self._current_status = status
        all_messages = list(self._response_messages)
        messages = list(all_messages)
        if self._active_event_handler is not None and self._streamed_message_counts:
            remaining_counts = dict(self._streamed_message_counts)
            filtered: list[IrisMessage] = []
            for message in messages:
                key = (message.role, message.text)
                used = remaining_counts.get(key, 0)
                if used > 0:
                    remaining_counts[key] = used - 1
                    continue
                filtered.append(message)
            messages = filtered
        response_type = self._response_type_for_status(status)
        if status == IrisStatus.COMPLETE and self._detail_type_override:
            response_type = self._detail_type_override
        topic = self._build_topic_context(status=status, response_type=response_type)
        details = self._build_details_content(all_messages, status=status, response_type=response_type, requires_confirmation=requires_confirmation)
        if (
            status == IrisStatus.COMPLETE
            and response_type in {"text", "markdown"}
            and topic.relationship == "new_topic"
        ):
            details.metadata["render_operation"] = "replace_workspace"
        conversation = self._build_conversation_content_from_details(details, all_messages, response_type=response_type)
        metadata: dict[str, Any] = {}
        if status == IrisStatus.CANCELLED:
            metadata["cancelled"] = True
        if requires_confirmation:
            metadata["awaiting_confirmation"] = True
        activity = self._activity_summary()
        if activity:
            metadata["activity"] = activity
        return IrisResponse(
            messages=messages,
            status=status,
            response_type=response_type,
            requires_confirmation=requires_confirmation,
            conversation=conversation,
            topic=topic,
            details=details,
            metadata=metadata,
        )

    def _note_session_state(self) -> None:
        projects = getattr(self, "project_service", None)
        manager = getattr(self, "session_manager", None)
        state = getattr(self, "state", None)
        if projects is None or manager is None or not isinstance(state, dict):
            return
        project_id = state.get("active_project_id")
        session = manager.get_active_session()
        if not project_id or session is None:
            return
        project = projects.get(str(project_id))
        if project is None:
            return
        messages = session.get_messages()
        if not messages:
            return
        summary = session.summary or " | ".join(str(item.get("content", ""))[:120] for item in messages[-3:] if item.get("role") == "user")
        try:
            projects.note_session(project, session_id=str(session.id), title=session.title, summary=summary, messages=len(messages))
        except (OSError, ValueError, RuntimeError, TypeError) as error:
            logger.debug("Session state not noted: %s", error)

    def _retention_job(self) -> Any:
        retention_cfg = self.config.get("retention") if isinstance(self.config.get("retention"), dict) else {}
        audit_folder = self.audit_stream.folder
        data_root = Path(self.config["memory_path"]).parent

        def files() -> list[Path]:
            return [audit_folder / name for name in ("audit.jsonl", "notifications.jsonl", "request_trace.jsonl", "actions.jsonl")] + [log_dir_for(self.config) / LOG_FILE_NAME]

        return audit_retention(files, capture_folders=lambda: [data_root / "Captures"], keep_days=int(retention_cfg.get("keep_days", 90)))

    def document_roots(self) -> list[Any]:
        return probe_roots(document_search_config(self.config).root_paths())

    def _active_session_id(self) -> str | None:
        manager = getattr(self, "session_manager", None)
        session = manager.get_active_session() if manager is not None else None
        return getattr(session, "id", None) if session is not None else None

    def _visible_scopes(self) -> tuple[str, ...]:
        state = getattr(self, "state", None)
        project_id = state.get("active_project_id") if isinstance(state, dict) else None
        return visible_scopes(project_id, self._active_session_id())

    def _resolve_scope(self, word: str | None) -> str:
        state = getattr(self, "state", None)
        project_id = state.get("active_project_id") if isinstance(state, dict) else None
        return resolve_scope(word, project_id=project_id, session_id=self._active_session_id())

    def _activity_summary(self) -> dict[str, Any]:
        handler = getattr(self, "why_handler", None)
        summary = getattr(handler, "summary", None)
        if not callable(summary):
            return {}
        try:
            return summary(getattr(self, "last_request_id", None)) or {}
        except (OSError, ValueError, RuntimeError, TypeError) as error:
            logger.debug("Activity summary unavailable: %s", error)
            return {}

    def _sink(self, text: str, role: str | None) -> None:
        normalized_role = self._normalize_role(role, text)
        self._emit_message(normalized_role, text)

    def _normalize_role(self, role: str | None, text: str) -> MessageRole:
        if role == "progress":
            return MessageRole.PROGRESS
        if role == "error":
            return MessageRole.ERROR
        lowered = text.lower()
        if "requires confirmation" in lowered or "awaiting confirmation" in lowered:
            return MessageRole.CONFIRMATION
        if lowered.startswith("error") or lowered.startswith("assistant could not"):
            return MessageRole.ERROR
        if lowered.startswith("i could not") or lowered.startswith("i need a valid"):
            return MessageRole.ERROR
        return MessageRole.SYSTEM

    def _emit_message(self, role: MessageRole, text: str, status: IrisStatus | None = None) -> None:
        message = IrisMessage(role=role, text=text)
        self._response_messages.append(message)
        if self._active_event_handler is not None:
            message_status = status or self._current_status
            self._active_event_handler(IrisEvent(status=message_status, message=message))
            key = (role, text)
            self._streamed_message_counts[key] = self._streamed_message_counts.get(key, 0) + 1

    def _emit_event(self, status: IrisStatus) -> None:
        self._current_status = status
        if self._active_event_handler is not None:
            self._active_event_handler(IrisEvent(status=status))

    def _prompt(self, prompt_text: PromptRequest | str) -> str:
        prompt_request = (
            prompt_text
            if isinstance(prompt_text, PromptRequest)
            else PromptRequest(
                prompt_id="legacy-prompt",
                prompt_type=PromptType.TEXT,
                text=prompt_text,
            )
        )
        self._emit_message(MessageRole.CONFIRMATION, prompt_request.text)
        provider = self._active_prompt_provider or self.prompt_provider or input
        if provider is None:
            return ""
        try:
            answer = provider(prompt_request)
        except TypeError:
            answer = provider(prompt_request.text)
        lowered = answer.strip().lower()
        if lowered == PROMPT_CANCEL_TOKEN:
            self._emit_message(MessageRole.USER, "Cancel")
            return answer
        if prompt_request.sensitive:
            self._emit_message(MessageRole.USER, "[hidden]")
            return answer
        display = answer if answer else "(empty)"
        self._emit_message(MessageRole.USER, display)
        return answer

    def _response_type_for_status(self, status: IrisStatus) -> str:
        if status == IrisStatus.INDEXING:
            return "index_summary"
        if status == IrisStatus.SEARCHING:
            return "search_results"
        if status == IrisStatus.AWAITING_CONFIRMATION:
            return "confirmation"
        if status == IrisStatus.CANCELLED:
            return "error"
        return "text"

    def _build_conversation_content_from_details(
        self,
        details: DetailContent,
        messages: list[IrisMessage],
        *,
        response_type: str,
    ) -> ConversationContent:
        if self._conversation_override_message:
            return ConversationContent(message=self._conversation_override_message, suggested_actions=[])

        if details.summary:
            return ConversationContent(
                message=self._summarize_conversation_message(details.summary, response_type=response_type),
                suggested_actions=[],
            )

        return self._build_conversation_content(messages, response_type=response_type)

    def _build_conversation_content(self, messages: list[IrisMessage], *, response_type: str) -> ConversationContent:
        assistant_messages = [message.text for message in messages if message.role == MessageRole.ASSISTANT and message.text.strip()]
        if assistant_messages:
            message = self._summarize_conversation_message("\n".join(assistant_messages).strip(), response_type=response_type)
        else:
            supporting_messages = [
                message.text
                for message in messages
                if message.role in {MessageRole.SYSTEM, MessageRole.PROGRESS, MessageRole.ERROR, MessageRole.CONFIRMATION} and message.text.strip()
            ]
            message = supporting_messages[-1].strip() if supporting_messages else ""
        actions: list[ActionSuggestion] = []
        return ConversationContent(message=message, suggested_actions=actions)

    def _summarize_conversation_message(self, text: str, *, response_type: str) -> str:
        normalized = re.sub(r"\r\n?", "\n", text).strip()
        if not normalized:
            return ""

        if response_type not in {"text", "markdown"} and len(normalized) <= 220 and "\n" not in normalized:
            return normalized

        paragraphs = [paragraph.strip() for paragraph in re.split(r"\n\s*\n", normalized) if paragraph.strip()]
        candidate = paragraphs[0] if paragraphs else normalized
        lines = []
        for line in candidate.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if re.match(r"^#{1,6}\s+", stripped):
                continue
            if re.match(r"^[-*•]\s+", stripped):
                continue
            lines.append(stripped)
        candidate = " ".join(lines).strip() if lines else candidate
        candidate = re.sub(r"\s+", " ", candidate).strip()
        if len(candidate) > 220:
            truncated = candidate[:217].rsplit(" ", 1)[0]
            candidate = f"{truncated}..." if truncated else candidate[:220].rstrip() + "..."
        return candidate

    def _build_details_content(
        self,
        messages: list[IrisMessage],
        *,
        status: IrisStatus,
        response_type: str,
        requires_confirmation: bool,
    ) -> DetailContent:
        detail_type = response_type
        title_map = {
            "index_summary": "Indexing summary",
            "search_results": "Search details",
            "confirmation": "Confirmation",
            "error": "Error details",
            "text": "Supporting details",
            "markdown": "Supporting details",
        }
        title = title_map.get(detail_type, "Supporting details")

        canonical = self._details_canonical_topic_state(status=status, response_type=response_type)
        show_topic_state_only = self._is_topic_state_request(self._last_user_message) and canonical is not None
        if show_topic_state_only:
            topic_metadata = dict(canonical.metadata or {})
            topic_metadata["render_operation"] = "replace_workspace"
            return DetailContent(
                type=canonical.type,
                section_id=canonical.section_id,
                title=canonical.title,
                content=canonical.content,
                summary=canonical.summary,
                items=canonical.items,
                actions=canonical.actions,
                metadata=topic_metadata,
            )

        summary = None
        if status == IrisStatus.CANCELLED:
            summary = "The request was cancelled."
        elif requires_confirmation:
            preview = self.action_executor.pending_confirmation_preview()
            summary = preview.summary if preview is not None else "An action is awaiting approval."
        elif messages:
            supporting_texts = [message.text for message in messages if message.role != MessageRole.USER and message.text.strip()]
            if supporting_texts:
                summary = supporting_texts[-1]

        content = self._detail_content_override if self._detail_content_override is not None else summary
        if content is None:
            content = ""

        confirmation_metadata: dict[str, Any] | None = None
        if requires_confirmation and self._detail_content_override is None:
            preview = self.action_executor.pending_confirmation_preview()
            if preview is not None:
                detail_type = "markdown"
                title = preview.title or title
                content = self._format_confirmation_preview(preview)
                summary = preview.summary
                confirmation_metadata = self._confirmation_metadata(preview)

        if self._detail_type_override in {"markdown", "text"}:
            detail_type = self._detail_type_override
        if self._detail_title_override:
            title = self._detail_title_override

        metadata: dict[str, Any] = {
            "render_operation": "replace_section" if detail_type in {"text", "markdown"} else "append",
        }
        if self._detail_metadata_override:
            metadata.update(self._detail_metadata_override)
        if confirmation_metadata is not None:
            metadata["confirmation"] = confirmation_metadata

        items = [
            {"role": message.role.value, "text": message.text}
            for message in messages
            if message.role != MessageRole.USER and message.text.strip()
        ]
        actions = list(self._detail_actions_override) if status == IrisStatus.COMPLETE else []
        self._section_counter += 1
        section_id = self._detail_section_id(detail_type, metadata)
        if canonical is not None and canonical.items:
            metadata["topic_state"] = canonical.items[0]
        if self._active_event_handler is not None:
            metadata["streamed"] = True
        return DetailContent(
            type=detail_type,
            section_id=section_id,
            title=title,
            content=content,
            summary=str(content).strip() if str(content).strip() else summary,
            items=items,
            actions=actions,
            metadata=metadata,
        )

    def _confirmation_metadata(self, preview: Any) -> dict[str, Any]:
        extra = dict(preview.metadata or {})
        payload: dict[str, Any] = {"summary": preview.summary, "irreversible": bool(extra.get("irreversible"))}
        for name in ("title", "target", "after", "impact"):
            value = getattr(preview, name, None)
            if value:
                payload[name] = value
        for name in ("diff", "diff_path"):
            if extra.get(name):
                payload[name] = extra[name]
        return payload

    def _format_confirmation_preview(self, preview: Any) -> str:
        sections: list[str] = []
        sections.append(f"Summary\n{preview.summary}")
        if preview.target:
            sections.append(f"Target\n{preview.target}")
        diff = str((preview.metadata or {}).get("diff") or "").strip()
        if diff:
            sections.append(f"Change\n```diff\n{diff}\n```")
        elif preview.after:
            sections.append(f"After\n```json\n{preview.after}\n```")
        if preview.impact:
            sections.append(f"Impact\n{preview.impact}")
        return "\n\n".join(section.strip() for section in sections if section.strip())

    def _detail_section_id(self, detail_type: str, metadata: dict[str, Any]) -> str:
        if detail_type not in {"text", "markdown"}:
            return f"section-{self._section_counter}"

        capability = str(metadata.get("capability", "")).strip().lower()
        if not capability:
            return "assistant-detail"

        variant = str(metadata.get("detail_variant", "")).strip().lower()
        if not variant:
            variant = str(metadata.get(f"{capability}_range", "")).strip().lower()

        tokens = ["capability", capability]
        if variant:
            tokens.append(re.sub(r"[^a-z0-9]+", "-", variant).strip("-"))
        return "-".join(item for item in tokens if item)

    def _is_topic_state_request(self, user_message: str) -> bool:
        lowered = (user_message or "").strip().lower()
        if not lowered:
            return False
        markers = (
            "where did we leave off",
            "current shortlist",
            "summarize everything we decided",
            "remaining options",
            "show the current state",
            "topic state",
        )
        return any(marker in lowered for marker in markers)

    def _details_canonical_topic_state(self, *, status: IrisStatus, response_type: str) -> DetailContent | None:
        if status != IrisStatus.COMPLETE or response_type not in {"text", "markdown"}:
            return None
        turn = self._last_coordinator_turn
        recalled = turn.recalled_context if turn is not None else None
        if not isinstance(recalled, dict):
            return None
        current = recalled.get("current_topic")
        if not isinstance(current, dict):
            return None

        title = str(current.get("title", "")).strip() or "Topic state"
        goal = str(current.get("goal", "")).strip()
        summary = goal or f"Canonical state for {title}"
        items = [
            {
                "topic_id": current.get("topic_id"),
                "topic_type": current.get("topic_type"),
                "version": current.get("version"),
                "goal": goal,
                "requirements": current.get("requirements", []),
                "items": current.get("items", []),
                "decisions": current.get("decisions", []),
                "open_questions": current.get("open_questions", []),
                "notes": current.get("notes", []),
            }
        ]
        metadata: dict[str, Any] = {"render_mode": "canonical_topic_state"}
        if self._active_event_handler is not None:
            metadata["streamed"] = True
        self._section_counter += 1
        return DetailContent(
            type="topic_state",
            section_id=f"section-{self._section_counter}",
            title=title,
            content="",
            summary=summary,
            items=items,
            actions=list(self._detail_actions_override),
            metadata=metadata,
        )

    def _build_topic_context(self, *, status: IrisStatus, response_type: str) -> TopicContext:
        message = self._last_user_message
        turn = self._last_coordinator_turn
        active_topic_id = turn.topic_id if turn is not None else None
        active_topic_title = turn.topic_title if turn is not None else None
        if (
            status == IrisStatus.COMPLETE
            and response_type in {"text", "markdown"}
            and active_topic_id is not None
            and active_topic_title is not None
        ):
            return TopicContext(id=str(active_topic_id), title=str(active_topic_title), relationship="continue")
        if status != IrisStatus.COMPLETE:
            return self._new_topic("System", relationship="new_topic")
        if response_type not in {"text", "markdown"}:
            return self._new_topic(self._topic_title_for_response_type(response_type), relationship="new_topic")

        proposed_title = self._extract_topic_title(message)
        if self._active_topic_id is None or self._active_topic_title is None:
            return self._new_topic(proposed_title, relationship="new_topic")

        if turn is not None and turn.relationship.continues_topic:
            return TopicContext(id=self._active_topic_id, title=self._active_topic_title, relationship="continue")

        if self._is_related_topic(proposed_title, self._active_topic_title):
            return TopicContext(id=self._active_topic_id, title=self._active_topic_title, relationship="related_topic")

        return self._new_topic(proposed_title, relationship="new_topic")

    def _new_topic(self, title: str, *, relationship: str) -> TopicContext:
        self._topic_counter += 1
        self._active_topic_id = f"topic-{self._topic_counter}"
        self._active_topic_title = title
        return TopicContext(id=self._active_topic_id, title=title, relationship=relationship)

    def _topic_title_for_response_type(self, response_type: str) -> str:
        mapping = {
            "index_summary": "Indexing",
            "search_results": "Search",
            "confirmation": "Confirmation",
            "error": "Error",
        }
        return mapping.get(response_type, "Task")

    def _extract_topic_title(self, user_message: str) -> str:
        normalized = re.sub(r"\s+", " ", (user_message or "").strip())
        if not normalized:
            return "General"

        lowered = normalized.lower()
        if lowered.startswith("now tell me about "):
            normalized = normalized[18:].strip()
            lowered = normalized.lower()

        if lowered in {"tell me more", "tell me more about it", "how does that affect humans?", "what about that?"}:
            return self._active_topic_title or "General"

        about_match = re.search(r"\babout\s+(.+)$", normalized, flags=re.IGNORECASE)
        if about_match:
            candidate = about_match.group(1).strip(" .?!")
            if candidate.lower() in {"it", "its", "that", "this", "them", "those"}:
                return self._active_topic_title or "General"
            return self._to_topic_title(candidate)

        explain_match = re.search(r"\b(explain|describe|compare)\b\s+(.+)$", normalized, flags=re.IGNORECASE)
        if explain_match:
            return self._to_topic_title(explain_match.group(2).strip(" .?!"))

        return self._to_topic_title(normalized)

    def _to_topic_title(self, value: str) -> str:
        cleaned = re.sub(r"\s+", " ", value).strip()
        if not cleaned:
            return "General"
        words = [word for word in re.split(r"\s+", cleaned) if word]
        clipped = " ".join(words[:4])
        return clipped[:1].upper() + clipped[1:]

    def _is_related_topic(self, candidate: str, active: str) -> bool:
        candidate_tokens = self._topic_tokens(candidate)
        active_tokens = self._topic_tokens(active)
        if not candidate_tokens or not active_tokens:
            return False
        overlap = candidate_tokens.intersection(active_tokens)
        return bool(overlap)

    def _topic_tokens(self, value: str) -> set[str]:
        stopwords = {
            "the",
            "a",
            "an",
            "about",
            "tell",
            "me",
            "more",
            "does",
            "that",
            "this",
            "and",
            "or",
            "of",
            "to",
            "on",
            "for",
            "with",
        }
        tokens = {token.lower() for token in re.findall(r"[A-Za-z0-9']+", value) if token}
        return {token for token in tokens if token not in stopwords}
