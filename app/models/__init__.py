"""ORM models for the asset register.

Design notes
- One `assets` table for every ISO 27002 5.9 category; category-specific fields
  live in the JSON `attributes` column so the register stays one searchable list.
- Dates that matter for alerts (warranty, support end, end of life, next review,
  disposal) are real columns so they can be filtered and indexed.
- Connector output never overwrites hand-entered data silently: it lands in
  `source_records` (raw, per source) and is reconciled onto an asset only for the
  fields the connector owns (see app/connectors/reconcile.py).

The models live in each domain package (``app/<domain>/models.py``, issue #415); this package imports them all,
so ``from app.models import Asset`` keeps working and every table is on ``Base.metadata`` once ``app.models`` is imported.
"""

from app.models.common import today_utc, utcnow  # noqa: F401

from app.platform.models import (  # noqa: F401
    User,
    SIGN_IN_FIELDS,
    SignInAccount,
    Company,
    CompanyTenant,
    SetupStageState,
    FindingTriageDecision,
    FirstDiscoverySnapshot,
    CustomRole,
    UserInvitation,
    EndedSession,
    RateLimit,
    AuditEvent,
    AppSetting,
    EmailLog,
    BackupRun,
    JobRun,
    Job,
    JobWorker,
    UserRecoveryCode,
    PasswordReset,
    ACCEPTED_TOKEN_PREFIXES,
    SCOPES,
    SCOPE_HELP,
    DEFAULT_SCOPES,
    ApiToken,
    AccessDecision,
    AccessReview,
    ServiceAccount,
    DEFAULT_LIFETIME_DAYS,
    LIFETIME_CHOICES,
    MAX_LIFETIME_DAYS,
    SERVICE_ACCOUNT_ROLES,
    expiry_from,
    resolve_token,
    hash_token,
    clean_scopes,
    issue_token,
    user_for_token,
    token_and_user,
)

from app.register.models import (  # noqa: F401
    Location,
    Supplier,
    PublisherLink,
    PortfolioRevision,
    SoftwareApplicationLink,
    Asset,
    AssetLink,
    EntityLink,
    Contract,
    ContractAsset,
    BusinessApplication,
    BusinessApplicationContract,
    BusinessApplicationAsset,
    TagCounter,
    ClassificationLevel,
    Category,
    CustomField,
    Team,
    TeamMember,
    ListView,
    SavedFilter,
    Tag,
    TagRule,
    AssetTag,
    AccessLimit,
    StockTake,
    StockTakeItem,
    StockTakeResult,
    AssetStageChange,
    DisposalBatch,
    DisposalEvidence,
    AssetRepair,
    AssetMove,
    BusinessService,
    CsvImportMapping,
    CsvImportJob,
    ReconciliationQueueItem,
    AssetDoNotMerge,
    ReconciliationDecision,
)

from app.connectors.models import (  # noqa: F401
    Integration,
    IntegrationRun,
    SourceRecord,
    SaasService,
    SoftwareEvidenceLink,
    SoftwareActivity,
    SoftwareSnapshot,
    SoftwareObservation,
    SoftwareMapping,
    SoftwareDecision,
    SoftwareDecisionHistory,
    DeviceSecurity,
    DeviceSecurityHistory,
    DeviceSoftwarePosture,
    DeviceSoftwarePostureHistory,
    CONNECTION_NAMES,
    first_company_id,
    Collector,
    CollectorUpload,
    CollectorUploadPage,
    ObservedConnection,
    RelationshipFeed,
    RelationshipRun,
    RelationshipFact,
    RelationshipReset,
    RelationshipIdentity,
)

from app.m365.models import (  # noqa: F401
    LicenceProduct,
    LicenceHolder,
    DirectoryAccount,
    PersonDirectoryLink,
    DirectoryRoleAssignment,
    DirectoryApp,
    DirectoryAppPermission,
    DirectoryAppAssignment,
    SharePointSite,
    SharePointSiteMember,
    Mailbox,
    ExchangeWorkerJob,
)

from app.reporting.models import (  # noqa: F401
    AlertSend,
    AlertList,
    AlertListPerson,
    Report,
    AssetDailyFact,
    LicenceDailyFact,
    Dashboard,
)

from app.collaboration.models import (  # noqa: F401
    CaseEvent,
    RelationshipDecision,
    FreshserviceReference,
    AssetConfirmation,
    CheckoutTerms,
    AssetCheckout,
    Comment,
    CommentMention,
    RecordFollow,
    Notification,
    NotificationPreference,
    ServiceDeskAddress,
    SendTemplate,
    ServiceRequest,
    ServiceRequestItem,
    ServiceRequestMail,
    Suggestion,
)

# 3.13.0 (#201): the listener that records every change of an asset's lifecycle stage (app/register/services/lifecycle.py).
import app.register.services.lifecycle  # noqa: E402,F401
