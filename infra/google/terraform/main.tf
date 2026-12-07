terraform {
  required_version = ">= 1.6"
  required_providers {
    google = {
      source = "hashicorp/google"
    }
    time = {
      source = "hashicorp/time"
    }
  }
}

variable "project" {
  description = "Google Cloud project id (HAIL_TERRAFORM_GOOGLE_PROJECT in .env). It needs billing on."
  type        = string
  validation {
    condition     = length(var.project) > 0
    error_message = "Set HAIL_TERRAFORM_GOOGLE_PROJECT in .env to the Google Cloud project id."
  }
}

variable "apis" {
  description = "Google APIs the key may call. To use another Google Cloud API with the same key, add its service name here."
  type        = list(string)
  default = [
    "places.googleapis.com", # number place search: Places API (New)
  ]
}

provider "google" {
  project = var.project
  # Signed in as a person (gcloud auth login --update-adc): bill the API calls
  # Terraform makes to this project.
  user_project_override = true
  billing_project       = var.project
}

# Every API the key may call, and the API Keys API that Terraform uses to make it.
resource "google_project_service" "apis" {
  for_each = toset(concat(var.apis, ["apikeys.googleapis.com"]))
  service  = each.value
  # Turning an API off on destroy could break other users of the project.
  disable_on_destroy = false
}

# Google needs about a minute after turning an API on before it answers.
resource "time_sleep" "apis_ready" {
  create_duration = "60s"
  depends_on      = [google_project_service.apis]
  # Wait again when the list changes, so a newly added API is ready before
  # the key's restrictions name it.
  triggers = {
    apis = join(",", sort(var.apis))
  }
}

# Google keeps a deleted key id for 30 days: after a destroy, change `name`
# (for example hail-cloud-2) before the next apply.
resource "google_apikeys_key" "cloud" {
  name         = "hail-cloud"
  display_name = "Hail Google Cloud key"

  restrictions {
    dynamic "api_targets" {
      for_each = var.apis
      content {
        service = api_targets.value
      }
    }
  }

  depends_on = [time_sleep.apis_ready]
}

output "key" {
  description = "GOOGLE_CLOUD_API_KEY for .env: terragrunt output -raw key"
  value       = google_apikeys_key.cloud.key_string
  sensitive   = true
}
