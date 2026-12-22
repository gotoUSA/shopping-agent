variable "region" {
  type    = string
  default = "ap-northeast-2"
}

variable "budget_email" {
  description = "Who gets the budget alerts. Only in terraform.tfvars, which git ignores."
  type        = string
}

variable "github_repository" {
  description = "owner/name; the server clones it without credentials."
  type        = string
  default     = "gotoUSA/shopping-agent"
}

variable "github_subject_prefix" {
  description = <<-EOT
    What GitHub puts in front of ":ref:..." in its OIDC token. This repository gets the
    format with fixed ids (repo:owner@id/name@id), so read it, do not write it by hand:
    gh api repos/OWNER/NAME/actions/oidc/customization/sub -q .sub_claim_prefix
  EOT
  type        = string
  validation {
    condition     = can(regex("^repo:[^*?:]+/[^*?:]+$", var.github_subject_prefix))
    error_message = "Must be repo:owner/name (with ids if GitHub reports them), without wildcards."
  }
}

variable "commit" {
  description = "Full SHA of a pushed commit whose agent image is in GHCR: the first version, and the server's scripts."
  type        = string
  validation {
    condition     = can(regex("^[0-9a-f]{40}$", var.commit))
    error_message = "Must be a full 40-character commit SHA."
  }
}

variable "shop_tag" {
  description = "Printed by deploy/server/prepare_seed.sh, which also makes the files in deploy/seed/."
  type        = string
  validation {
    condition     = can(regex("^[0-9a-f]{12}$", var.shop_tag))
    error_message = "Must be the 12-character tag."
  }
}

variable "site_address" {
  description = "Host name to serve. Empty: <the server's IP>.sslip.io, which needs no account."
  type        = string
  default     = ""
}

variable "lifetime_days" {
  description = "The server deletes itself this many days after its first start (002 D3)."
  type        = number
  default     = 4
}
