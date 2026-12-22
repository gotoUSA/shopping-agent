# 002 D1: one server for a few days. State stays in a file on the PC that ran
# apply (ignored by git); it holds no secrets, because none pass through here (D7).
terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.75"
    }
    archive = { # zips infra/alert/handler.py on this PC
      source  = "hashicorp/archive"
      version = "~> 2.7"
    }
  }
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { Project = local.name } # to search for leftovers after destroy
  }
}

locals {
  name           = "shopping-agent"
  parameter_path = "/shopping-agent" # deploy/server/secrets.sh writes here
}
