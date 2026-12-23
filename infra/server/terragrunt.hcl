# One EC2 server that runs the Compose stack, as an alternative to a VM you
# create by hand (docs/public/self-host/vm-deploy.md). Optional for
# self-hosters, which is why it is not in infra/terraform. Reads the state
# settings from the repo's .env, like infra/terragrunt.hcl.

locals {
  env_file = "${get_repo_root()}/.env"

  aws_profile  = get_env("AWS_PROFILE", "")
  state_region = run_cmd("--terragrunt-quiet", "bash", "-c", "source ${local.env_file} && echo -n \"$${HAIL_TERRAFORM_STATE_REGION:-$${AWS_REGION:-us-east-1}}\"")
  state_bucket = run_cmd("--terragrunt-quiet", "bash", "-c", "source ${local.env_file} && echo -n \"$HAIL_TERRAFORM_STATE_BUCKET\"")
  lock_table   = run_cmd("--terragrunt-quiet", "bash", "-c", "source ${local.env_file} && echo -n \"$HAIL_TERRAFORM_LOCK_TABLE\"")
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
    key            = "server/terraform.tfstate"
    region         = local.state_region
    encrypt        = true
    dynamodb_table = local.lock_table
    profile        = local.aws_profile
  }
}

inputs = {
  # Not AWS_REGION: that one is the SES region. The server sits next to the
  # voice model instead (ANTHROPIC_BEDROCK_REGION), because every reply in a
  # call waits for it.
  region         = "eu-central-1"
  aws_profile    = local.aws_profile
  ssh_public_key = trimspace(file(pathexpand("~/.ssh/id_ed25519.pub")))
}
