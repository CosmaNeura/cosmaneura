variable "tags" {
  description = "A map of tags to add to all resources"
  type        = map(string)

  default = {
    environment = "production"
    managed     = true
  }
}

variable "enable_public_phi_observability" {
  description = "Create PHI-free public-pilot metrics, alerts, diagnostics, and routing after staging approval."
  type        = bool
  default     = false
}

variable "enable_session_prep_production_worker_heartbeat" {
  description = "Enable the fixed PHI-free Session Prep worker heartbeat in production after monitor and failure/recovery routing acceptance."
  type        = bool
  default     = false
}

variable "public_phi_alert_email" {
  description = "Approved role mailbox for public-PHI alerts; required only when observability is enabled."
  type        = string
  default     = ""
  sensitive   = true

  validation {
    condition     = var.public_phi_alert_email == "" || can(regex("^[^@[:space:]]+@[^@[:space:]]+\\.[^@[:space:]]+$", var.public_phi_alert_email))
    error_message = "public_phi_alert_email must be empty or a valid role mailbox"
  }
}

variable "public_phi_support_owner" {
  description = "Approved non-personal support-owner role slug; required only when observability is enabled."
  type        = string
  default     = ""

  validation {
    condition     = var.public_phi_support_owner == "" || can(regex("^[a-z0-9][a-z0-9-]{2,62}$", var.public_phi_support_owner))
    error_message = "public_phi_support_owner must be empty or a 3-63 character lowercase role slug"
  }
}

variable "onepassword_tags" {
  description = "A map of tags to add to all opentofu-generated 1p items"
  type        = list(string)

  default = [
    "terraform-managed"
  ]
}

variable "production_container_apps_egress_ipv4" {
  description = "Operator-supplied outbound IPv4 address shared by the production Container Apps; required for each plan and checked against refreshed scheduler state."
  type        = string

  validation {
    condition = (
      can(regex("^([0-9]{1,3}\\.){3}[0-9]{1,3}$", var.production_container_apps_egress_ipv4)) &&
      can(cidrhost("${var.production_container_apps_egress_ipv4}/32", 0)) &&
      try(cidrhost("${var.production_container_apps_egress_ipv4}/32", 0), "0.0.0.0") != "0.0.0.0"
    )
    error_message = "production_container_apps_egress_ipv4 must be a valid IPv4 address other than 0.0.0.0, which Azure treats as allowing every Azure service"
  }
}

variable "adopt_existing_production_postgres_egress_rule" {
  description = "Adopt the exact production ACA PostgreSQL firewall rule created before the broad live rule was removed. Disable only in provider-mocked tests, where imports are unsupported."
  type        = bool
  default     = true
}

# variables which should be exposed publicly in the azure ui
variable "python_secret_vars" {
  description = "ENV vars which need to remain secret"
  type        = set(string)
  default = [
    "DATABASE_URL", "REDIS_URL",
    "SESSION_SECRET_KEY",
    # fernet key for encrypting oauth tokens at rest (doctor_video_integration)
    "ENCRYPTION_KEY",
    "CLERK_PRIVATE_KEY",
    "SENTRY_DSN", "ASSEMBLY_API_KEY", "SMTP_URL",
    # azure openai secret
    "AZURE_OPENAI_API_KEY",
    # azure upload
    "AZURE_UPLOADS_ACCOUNT_NAME", "AZURE_UPLOADS_ACCOUNT_KEY", "AZURE_UPLOADS_ACCOUNT_URL",
    # azure de-identification secrets
    "AZURE_DEID_TENANT_ID", "AZURE_DEID_CLIENT_ID", "AZURE_DEID_CLIENT_SECRET", "AZURE_DEID_ENDPOINT",
    # recall.ai
    "RECALL_API_KEY",
    # zoom oauth
    "ZOOM_CLIENT_ID", "ZOOM_CLIENT_SECRET", "ZOOM_SECRET_TOKEN"
  ]
}

# Secrets used only by the HTTP API. Keep capability-bearing values out of
# worker, scheduler, and migration workloads.
variable "python_api_only_secret_vars" {
  description = "Secret ENV vars exposed only to the API Container App"
  type        = set(string)
  default = [
    "SOVEREIGN_RECORD_GRANT_SECRET",
    "RECALL_WEBHOOK_SECRET",
  ]
}

# Non-secret HTTP-API-only flags. Mirrors staging's ACCOUNT_SELF_DELETE
# API-only public wiring; keep these off worker, scheduler, and migrations.
variable "python_api_only_public_vars" {
  description = "Non-secret ENV vars exposed only to the API Container App"
  type        = set(string)
  default = [
    "ACCOUNT_SELF_DELETE_ENABLED",
  ]
}

# Stripe's maintenance key is needed by the API and worker, while the webhook
# signing secret is API-only. Neither capability belongs in migrations,
# scheduler.
variable "python_billing_secret_vars" {
  description = "Stripe secret ENV vars exposed only to API and worker"
  type        = set(string)
  default = [
    "STRIPE_SECRET_KEY",
  ]
}

variable "python_billing_api_only_secret_vars" {
  description = "Stripe secret ENV vars exposed only to the API"
  type        = set(string)
  default = [
    "STRIPE_WEBHOOK_SECRET",
  ]
}

variable "python_billing_public_vars" {
  description = "Non-secret Stripe configuration exposed only to API and worker"
  type        = set(string)
  default = [
    "STRIPE_INTEGRATION_ENABLED", "STRIPE_BILLING_ENABLED", "PUBLIC_ONBOARDING_ENABLED", "STRIPE_ACCOUNT_ID",
    "STRIPE_PRICE_ID", "STRIPE_MCD_PRICE_ID", "STRIPE_LEGACY_PRICE_IDS", "STRIPE_API_VERSION", "STRIPE_LIVE_MODE",
    "STRIPE_PORTAL_CONFIGURATION_ID",
  ]
}


# container configuration which does not need to be secret
variable "python_public_vars" {
  description = "ENV vars which can be public"
  type        = set(string)
  default = [
    "LOG_LEVEL", "EMAIL_FROM_ADDRESS", "PORT", "ALLOWED_HOST_LIST", "INTAKE_CHAT_DOMAIN",
    # part of azure openai configuration
    "AZURE_OPENAI_ENDPOINT",
    # upload container names
    "AZURE_UPLOADS_CONTAINER_NAME", "AZURE_UPLOADS_EXAMPLE_NOTES_CONTAINER_NAME",
    # zoom oauth redirects and the source-controlled watchdog rollout gate
    "ZOOM_REDIRECT_URI", "ZOOM_SUCCESS_REDIRECT", "ZOOM_WATCHDOG_ENABLED", "ZOOM_PROD_EXTRA_EMAIL_DIGESTS",
    # public origin of this backend, used to build the zak_url that Recall
    # bots fetch on join
    "API_BASE_URL", "RECALL_API_BASE",
    # app-only Entra authentication for the feature-flagged Scribe workload route
    "SCRIBE_HANDOFF_ENABLED", "ENTRA_TENANT_ID", "SCRIBE_API_AUDIENCE",
    "SCRIBE_CALLER_CLIENT_ID", "SCRIBE_RECONCILER_CALLER_CLIENT_ID",
    # capability authorization remains independent of Authority Kernel rollout
    "AUTHORITY_CLERK_ISSUER",
    "DURABLE_WEBHOOK_INBOX_ENABLED",
    # Explicit default-off production input, shared by API/worker/scheduler.
    "HELD_MEDICATION_WRITES_ENABLED"
  ]

  validation {
    condition = length(setintersection(var.python_public_vars, toset([
      "AGENT_API_AUDIENCE",
      "AGENT_API_ENABLED",
      "AGENT_API_SOVEREIGN_CLIENT_IDS",
      "AUTHORITY_KERNEL_ENABLED",
      "MOUNT_CONTEXT_SESSION_MAX_AGE_SECONDS",
      "MOUNT_CONTEXT_TOKEN_REFRESH_AFTER_SECONDS",
      "MOUNT_CONTEXT_TOKEN_TTL_SECONDS",
      "SESSION_PREP_PROVIDER_CLERK_SUBJECTS",
      "SESSION_PREP_PROVIDER_ENABLED",
      "AUTO_MIGRATE_ON_STARTUP",
      "SCRIBE_CAPTURE_ENABLED",
      "SCRIBE_NATIVE_WORKLOAD_ENABLED",
      "SCRIBE_NATIVE_WORKLOAD_AUDIENCE",
      "SCRIBE_NATIVE_WORKLOAD_CLIENT_ID",
      "SCRIBE_NATIVE_PROVIDER_CONTEXT_ENABLED",
      "SCRIBE_NATIVE_EXISTING_PATIENT_VISITS_ENABLED",
      "SCRIBE_NATIVE_VISIT_ACTIONS_V2_ENABLED",
      "SCRIBE_CAPTURE_LONG_VISITS_ENABLED",
      "SCRIBE_CAPTURE_NOTES_ENABLED",
      "SCRIBE_CAPTURE_RECOVERY_ENABLED",
      "SCRIBE_CAPTURE_SOURCE_ENABLED",
      "SCRIBE_CAPTURE_UPLOAD_ORIGINS",
      "SCRIBE_CAPTURE_WORKING_TRANSCRIPTS_ENABLED",
      "SCRIBE_COMBINED_SESSION_PREPARATION_ENABLED",
      "SCRIBE_ENCOUNTER_CREATION_ENABLED",
      "SCRIBE_ENCOUNTER_PREP_ENABLED",
      "ZOOM_DURABLE_CAPTURE_BINDINGS_ENABLED",
      "SCRIBE_CANCELLATION_LEDGER_READY",
      "SCRIBE_CANCELLATION_ENABLED",
      "SCRIBE_CANCELLATION_GRACE_DAYS",
      "SCRIBE_CANCELLATION_PHI_SCOPE",
      "SCRIBE_CANCELLATION_POLICY_SHA256",
      "SCRIBE_WORKFLOW_IDENTITY_REUSE_ENABLED",
      "SCRIBE_WORKFLOW_HTTP_POOL_ENABLED",
    ]))) == 0
    error_message = "Session Prep, native Scribe, durable Zoom, cancellation, and workflow-client rollout settings are source-controlled separately and cannot be supplied through python_public_vars"
  }
}

variable "session_prep_production_rollout" {
  description = "Source-controlled global production rollout for provider Session Prep. Defaults are dark; activation requires a reviewed Tier-2 production plan and a separately built provider frontend/Sovereign pair. Current provider/practice/BAA/entitlement access controls eligibility."
  type = object({
    enabled             = bool
    sovereign_client_id = string
    agent_api_audience  = string
  })
  nullable = false
  default = {
    enabled             = false
    sovereign_client_id = ""
    agent_api_audience  = ""
  }

  validation {
    condition = !var.session_prep_production_rollout.enabled || (
      can(regex("^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$", var.session_prep_production_rollout.sovereign_client_id)) &&
      var.session_prep_production_rollout.sovereign_client_id != "00000000-0000-0000-0000-000000000000" &&
      can(regex("^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$", var.session_prep_production_rollout.agent_api_audience)) &&
      var.session_prep_production_rollout.agent_api_audience != "00000000-0000-0000-0000-000000000000"
    )
    error_message = "Session Prep production activation requires nonzero canonical Entra audience and Sovereign client UUIDs"
  }
}

variable "scribe_native_workload_rollout" {
  description = "Default-off singleton Scribe native-facade caller and Core audience with optional native context, existing-patient visit and full native v2 gates. Does not enable Session Prep, global Agent API/Authority Kernel or capture gates."
  type = object({
    enabled                         = bool
    audience                        = string
    client_id                       = string
    provider_context_enabled        = optional(bool, false)
    existing_patient_visits_enabled = optional(bool, false)
    native_visit_actions_v2_enabled = optional(bool, false)
  })
  nullable = false
  default = {
    enabled   = false
    audience  = ""
    client_id = ""
  }

  validation {
    condition = !var.scribe_native_workload_rollout.enabled || (
      can(regex("^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$", var.scribe_native_workload_rollout.audience)) &&
      var.scribe_native_workload_rollout.audience != "00000000-0000-0000-0000-000000000000" &&
      can(regex("^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$", var.scribe_native_workload_rollout.client_id)) &&
      var.scribe_native_workload_rollout.client_id != "00000000-0000-0000-0000-000000000000" &&
      var.scribe_native_workload_rollout.client_id != var.session_prep_production_rollout.sovereign_client_id
    )
    error_message = "native workload activation requires one canonical nonzero Core audience and distinct Scribe receiver client UUID"
  }
  validation {
    condition     = !var.scribe_native_workload_rollout.provider_context_enabled || var.scribe_native_workload_rollout.enabled
    error_message = "native provider context reads require the dedicated native workload boundary"
  }
  validation {
    condition = !var.scribe_native_workload_rollout.existing_patient_visits_enabled || (
      var.scribe_native_workload_rollout.enabled && var.scribe_native_workload_rollout.provider_context_enabled
    )
    error_message = "native existing-patient visits require current provider context and the dedicated native workload boundary"
  }
  validation {
    condition = !var.scribe_native_workload_rollout.native_visit_actions_v2_enabled || (
      var.scribe_native_workload_rollout.enabled &&
      var.scribe_native_workload_rollout.provider_context_enabled &&
      var.scribe_native_workload_rollout.existing_patient_visits_enabled
    )
    error_message = "full native v2 visit actions require the dedicated workload, current provider context and existing native visit gates"
  }
}

variable "scribe_native_production_rollout" {
  description = "Source-controlled production rollout for native Scribe and durable Zoom behavior. Defaults are dark and changes require a reviewed Tier-2 production plan."
  type = object({
    capture_enabled                       = bool
    capture_long_visits_enabled           = bool
    capture_notes_enabled                 = bool
    capture_recovery_enabled              = bool
    capture_source_enabled                = bool
    capture_upload_origins                = set(string)
    capture_working_transcripts_enabled   = bool
    combined_session_preparation_enabled  = bool
    encounter_creation_enabled            = bool
    encounter_prep_enabled                = bool
    zoom_durable_capture_bindings_enabled = bool
  })
  nullable = false
  default = {
    capture_enabled                       = false
    capture_long_visits_enabled           = false
    capture_notes_enabled                 = false
    capture_recovery_enabled              = false
    capture_source_enabled                = false
    capture_upload_origins                = []
    capture_working_transcripts_enabled   = false
    combined_session_preparation_enabled  = false
    encounter_creation_enabled            = false
    encounter_prep_enabled                = false
    zoom_durable_capture_bindings_enabled = false
  }

  validation {
    condition = !var.scribe_native_production_rollout.capture_enabled || alltrue([
      var.enable_scribe_workflow,
      length(var.scribe_native_production_rollout.capture_upload_origins) > 0,
    ])
    error_message = "Native capture requires the separately reviewed Scribe workflow and at least one exact upload origin"
  }

  validation {
    condition = var.scribe_native_production_rollout.capture_enabled || !anytrue([
      var.scribe_native_production_rollout.capture_long_visits_enabled,
      var.scribe_native_production_rollout.capture_notes_enabled,
      var.scribe_native_production_rollout.capture_recovery_enabled,
      var.scribe_native_production_rollout.capture_source_enabled,
      var.scribe_native_production_rollout.capture_working_transcripts_enabled,
      var.scribe_native_production_rollout.combined_session_preparation_enabled,
      var.scribe_native_production_rollout.encounter_prep_enabled,
    ])
    error_message = "Native capture subfeatures require capture_enabled"
  }

  validation {
    condition = alltrue([
      for origin in var.scribe_native_production_rollout.capture_upload_origins :
      can(regex("^https://[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+(:443)?$", origin))
    ])
    error_message = "Capture upload origins must be exact HTTPS origins with no credentials, path, query, fragment, whitespace, wildcard, or non-443 port"
  }
}

variable "enable_scribe_workflow" {
  description = "Enable passwordless calls from the platform web API to the private Scribe API."
  type        = bool
  default     = false
}

variable "scribe_service_base_url" {
  description = "Private HTTPS origin of the Scribe API; contains no credential."
  type        = string
  default     = ""

  validation {
    condition = (
      !var.enable_scribe_workflow ||
      can(regex("^https://", var.scribe_service_base_url))
    )
    error_message = "scribe_service_base_url must be HTTPS when Scribe workflow calls are enabled"
  }
}

variable "scribe_service_scope" {
  description = "Scribe Entra API scope in api://<app-id>/.default form; contains no credential."
  type        = string
  default     = ""

  validation {
    condition = (
      !var.enable_scribe_workflow ||
      can(regex("^api://.+/\\.default$", var.scribe_service_scope))
    )
    error_message = "scribe_service_scope must use api://<app-id>/.default when enabled"
  }
}

variable "scribe_service_timeout_seconds" {
  description = "Timeout for one platform-to-Scribe API request; keep aligned with the application fallback for non-Terraform entry points."
  type        = number
  default     = 60

  validation {
    condition     = var.scribe_service_timeout_seconds >= 1 && var.scribe_service_timeout_seconds <= 60
    error_message = "scribe_service_timeout_seconds must be between 1 and 60"
  }
}

variable "enable_deid_managed_identity" {
  description = "Switch the production worker from the retained client-secret rollback path to its preflight-verified DeID managed identity."
  type        = bool
  default     = false
}

variable "deid_managed_identity_compatible_worker_image_tag" {
  description = "Exact reviewed Core commit tag that is live on the worker before managed-identity activation; leave not-deployed while the gate is off."
  type        = string
  default     = "not-deployed"

  validation {
    condition     = var.deid_managed_identity_compatible_worker_image_tag == "not-deployed" || can(regex("^[0-9a-f]{40}$", var.deid_managed_identity_compatible_worker_image_tag))
    error_message = "deid_managed_identity_compatible_worker_image_tag must be not-deployed or an exact 40-character lowercase Git SHA"
  }
}

variable "deploy_parallel_vnet_environment" {
  description = "Create the empty East US VNet-integrated platform foundation after a separately approved plan."
  type        = bool
  default     = false
}

variable "parallel_platform_location" {
  description = "Target region for the parallel platform network and Container Apps environment."
  type        = string
  default     = "eastus"
}

variable "parallel_platform_vnet_address_space" {
  description = "Non-overlapping address space for the parallel platform VNet."
  type        = list(string)
  default     = ["10.43.0.0/16"]

  validation {
    condition     = length(var.parallel_platform_vnet_address_space) > 0 && alltrue([for prefix in var.parallel_platform_vnet_address_space : can(cidrnetmask(prefix))])
    error_message = "parallel_platform_vnet_address_space must contain valid CIDR prefixes"
  }
}

variable "parallel_platform_container_apps_subnet_address_prefixes" {
  description = "Dedicated subnet prefixes for the parallel Container Apps workload-profile environment."
  type        = list(string)
  default     = ["10.43.2.0/23"]

  validation {
    condition     = length(var.parallel_platform_container_apps_subnet_address_prefixes) > 0 && alltrue([for prefix in var.parallel_platform_container_apps_subnet_address_prefixes : can(cidrnetmask(prefix))])
    error_message = "parallel_platform_container_apps_subnet_address_prefixes must contain valid CIDR prefixes"
  }
}

variable "scribe_virtual_network_id" {
  description = "Resource ID of the Scribe VNet to peer for an approved synthetic connectivity phase."
  type        = string
  default     = ""

  validation {
    condition = (
      var.scribe_virtual_network_id == "" ||
      can(regex("^/subscriptions/[^/]+/resourceGroups/[^/]+/providers/Microsoft\\.Network/virtualNetworks/[^/]+$", var.scribe_virtual_network_id))
    )
    error_message = "scribe_virtual_network_id must be an Azure virtual network resource ID"
  }
}

variable "deploy_parallel_private_data_endpoints" {
  description = "Add private endpoints from the parallel East US VNet to the current PostgreSQL, Redis, and uploads storage after separate review."
  type        = bool
  default     = false
}

variable "parallel_platform_private_endpoint_subnet_address_prefixes" {
  description = "Dedicated subnet prefixes for cross-region private endpoints used during migration."
  type        = list(string)
  default     = ["10.43.1.0/24"]

  validation {
    condition     = length(var.parallel_platform_private_endpoint_subnet_address_prefixes) > 0 && alltrue([for prefix in var.parallel_platform_private_endpoint_subnet_address_prefixes : can(cidrnetmask(prefix))])
    error_message = "parallel_platform_private_endpoint_subnet_address_prefixes must contain valid CIDR prefixes"
  }
}

variable "deploy_parallel_network_smoke_job" {
  description = "Create a manual, scale-to-zero synthetic job in the parallel environment after its image and private network are approved."
  type        = bool
  default     = false
}

variable "parallel_network_smoke_image_repository" {
  description = "Repository path in the existing ACR for the synthetic network probe image."
  type        = string
  default     = "cosmaneura/platform-network-smoke"
}

variable "parallel_network_smoke_image_tag" {
  description = "Immutable commit SHA for the synthetic network probe image."
  type        = string
  default     = "not-built"

  validation {
    condition     = var.parallel_network_smoke_image_tag == "not-built" || can(regex("^[0-9a-f]{7,64}$", var.parallel_network_smoke_image_tag))
    error_message = "parallel_network_smoke_image_tag must be not-built or a lowercase hexadecimal commit SHA"
  }
}

variable "parallel_scribe_private_base_url" {
  description = "Private HTTPS Scribe origin used only by the synthetic network probe; contains no credential."
  type        = string
  default     = ""

  validation {
    condition = (
      var.parallel_scribe_private_base_url == "" ||
      can(regex("^https://[^/]+/?$", var.parallel_scribe_private_base_url))
    )
    error_message = "parallel_scribe_private_base_url must be an HTTPS origin without a path"
  }
}

# start commands for the container types
data "external" "procfile" {
  program     = ["yq", "Procfile", "--output-format", "json"]
  working_dir = "${path.module}/.."
}

# contains all of the production secrets required for container configuration
# use `data.external.secrets.result[KEY]` to access this data
data "external" "secrets" {
  # Run `just direnv_export .env.production.backend` to inspect results
  program     = ["just", "direnv_export", ".env.production.backend"]
  working_dir = "${path.module}/.."
}

# This read-only guard makes the selector an adoption mechanism, never a bulk
# cutover mechanism.  Phase A may add the unused v2 value while all workloads
# still select database-url.  Selecting v2 is accepted only after the staged
# operator has already moved all four live workloads and retained the old
# rollback secret.
data "external" "database_url_live_guard" {
  program = ["python", "${path.module}/database_url_live_guard.py"]
  query = {
    resource_group  = azurerm_resource_group.main.name
    selected_secret = local.database_url_secret_name
    subscription_id = local.azure_subscription_id
    v2_enabled      = local.database_url_v2_enabled_text
  }
}

# Activation is adoption-only. The first default-off apply attaches and grants
# the identity; a later reviewed plan may switch authentication only after this
# read-only guard verifies that exact live prerequisite state.
data "external" "deid_managed_identity_live_guard" {
  program = ["python", "${path.module}/deid_managed_identity_live_guard.py"]
  query = {
    compatible_worker_image_tag = var.deid_managed_identity_compatible_worker_image_tag
    enabled                     = tostring(var.enable_deid_managed_identity)
    expected_deid_endpoint      = data.external.secrets.result["AZURE_DEID_ENDPOINT"]
    identity_name               = "${local.base_name}-health-services"
    resource_group              = azurerm_resource_group.main.name
    service_name                = local.deid_service_name
    subscription_id             = local.azure_subscription_id
    worker_name                 = "${local.base_name}-worker"
  }
}
