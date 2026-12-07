# Hail's general Google Cloud API key (GOOGLE_CLOUD_API_KEY) and the Google
# APIs it may call. Separate from infra/terraform (AWS), so an AWS apply needs
# no Google sign-in. Reads the project from the repo's .env and keeps state in
# the same S3 bucket as the other stacks.
#
# Once:  gcloud auth login --update-adc
# Then:  cd infra/google && terragrunt apply
# Key:   terragrunt output -raw key   (GOOGLE_CLOUD_API_KEY in .env)
#
# The project is HAIL_TERRAFORM_GOOGLE_PROJECT in .env, not
# GOOGLE_CLOUD_PROJECT: that one switches Gemini speech to Vertex AI.

locals {
  env_file = "${get_repo_root()}/.env"

  aws_profile    = get_env("AWS_PROFILE", "")
  state_region   = run_cmd("--terragrunt-quiet", "bash", "-c", "source ${local.env_file} && echo -n \"$${HAIL_TERRAFORM_STATE_REGION:-$${AWS_REGION:-us-east-1}}\"")
  state_bucket   = run_cmd("--terragrunt-quiet", "bash", "-c", "source ${local.env_file} && echo -n \"$HAIL_TERRAFORM_STATE_BUCKET\"")
  lock_table     = run_cmd("--terragrunt-quiet", "bash", "-c", "source ${local.env_file} && echo -n \"$HAIL_TERRAFORM_LOCK_TABLE\"")
  google_project = run_cmd("--terragrunt-quiet", "bash", "-c", "source ${local.env_file} && echo -n \"$HAIL_TERRAFORM_GOOGLE_PROJECT\"")
}

terraform {
  source = "./terraform"
}

remote_state {
  backend = "s3"
  generate = {
    path      = "backend.tf"
    if_exists = "overwrite_terragrunt"
  }
  config = {
    bucket         = local.state_bucket
    key            = "google/terraform.tfstate"
    region         = local.state_region
    encrypt        = true
    dynamodb_table = local.lock_table
    profile        = local.aws_profile
  }
}

inputs = {
  project = local.google_project
}
