# Source-controlled automatic Scribe activation cohort (API-only).
# Variable defaults stay dark so provider-mocked tests remain additive-safe.
# Production live values come from production_live_settings.tf when
# use_production_live_settings_pin=true (the default).

variable "scribe_automatic_activation_production_rollout" {
  description = "API-only automatic Scribe activation capability and practice TypeID cohort. Defaults are dark; the production live settings pin projects live values when enabled."
  type = object({
    enabled       = bool
    practice_refs = string
  })
  nullable = false
  default = {
    enabled       = false
    practice_refs = ""
  }

  validation {
    condition = var.scribe_automatic_activation_production_rollout.enabled || (
      var.scribe_automatic_activation_production_rollout.practice_refs == ""
    )
    error_message = "automatic activation practice_refs must stay empty while the capability is dark"
  }

  validation {
    condition = !var.scribe_automatic_activation_production_rollout.enabled || (
      var.scribe_automatic_activation_production_rollout.practice_refs != "" &&
      length(split(",", var.scribe_automatic_activation_production_rollout.practice_refs)) <= 32 &&
      length(split(",", var.scribe_automatic_activation_production_rollout.practice_refs)) == length(toset(split(",", var.scribe_automatic_activation_production_rollout.practice_refs))) &&
      alltrue([
        for ref in split(",", var.scribe_automatic_activation_production_rollout.practice_refs) :
        can(regex("^practice_[0-7][0-9a-hjkmnp-tv-z]{25}$", ref))
      ])
    )
    error_message = "automatic activation requires a unique comma-joined practice TypeID cohort with no spaces when enabled"
  }
}

locals {
  # Capability and cohort stay API-only; worker and scheduler never project them.
  scribe_activation_api_public_values = {
    SCRIBE_AUTOMATIC_ACTIVATION_ENABLED = tostring(local.effective_scribe_automatic_activation_production_rollout.enabled)
    SCRIBE_ACTIVATION_PRACTICE_REFS     = local.effective_scribe_automatic_activation_production_rollout.practice_refs
  }

  scribe_activation_controlled_env_names = toset(keys(local.scribe_activation_api_public_values))

  scribe_activation_api_generic_env_names = setunion(
    var.python_public_vars,
    var.python_billing_public_vars,
    var.python_secret_vars,
    var.python_api_only_secret_vars,
    var.python_api_only_public_vars,
    var.python_billing_secret_vars,
    var.python_billing_api_only_secret_vars,
  )

  scribe_activation_api_env_name_collisions = setintersection(
    local.scribe_activation_controlled_env_names,
    local.scribe_activation_api_generic_env_names,
  )
}
