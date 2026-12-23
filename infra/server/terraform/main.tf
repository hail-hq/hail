# A single server for the Compose stack: fixed IPv4, no load balancer (Caddy
# is the TLS edge). It holds no data, so it can be replaced at any time.

terraform {
  required_version = ">= 1.6"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

variable "region" {
  description = "AWS region of the server. Pick the one nearest to your voice model."
  type        = string
}

variable "aws_profile" {
  description = "Local AWS profile. Empty uses the default credential chain."
  type        = string
  default     = ""
}

variable "instance_type" {
  description = "Must be x86: the images are built for amd64. During a deploy the old and new voicebot run side by side, and each live call is its own process, so size for memory first."
  type        = string
  default     = "r6a.large"
}

variable "disk_gb" {
  description = "Root disk. A deploy needs 20 GiB free before it pulls images."
  type        = number
  default     = 80
}

variable "ssh_public_key" {
  description = "Public key that can log in as the ubuntu user."
  type        = string
}

provider "aws" {
  region  = var.region
  profile = var.aws_profile != "" ? var.aws_profile : null

  default_tags {
    tags = { Project = "hail" }
  }
}

data "aws_ssm_parameter" "ubuntu" {
  name = "/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id"
}

# Not every region has a zone "a", and not every zone has every instance type.
data "aws_ec2_instance_type_offerings" "server" {
  location_type = "availability-zone"

  filter {
    name   = "instance-type"
    values = [var.instance_type]
  }
}

data "aws_subnets" "default" {
  filter {
    name   = "default-for-az"
    values = ["true"]
  }

  filter {
    name   = "availability-zone"
    values = data.aws_ec2_instance_type_offerings.server.locations
  }
}

data "aws_subnet" "main" {
  id = sort(data.aws_subnets.default.ids)[0]
}

resource "aws_key_pair" "admin" {
  key_name   = "hail-server"
  public_key = var.ssh_public_key
}

# Docker's own firewall rules bypass ufw, so the security group is the
# firewall. SSH is open to all addresses because GitHub's deploy runners have
# no fixed ones; Ubuntu's image accepts keys only, no passwords.
resource "aws_security_group" "server" {
  name        = "hail-server"
  description = "Hail server: SSH, HTTP, HTTPS"
  vpc_id      = data.aws_subnet.main.vpc_id
}

resource "aws_vpc_security_group_ingress_rule" "server" {
  for_each = {
    ssh   = { protocol = "tcp", port = 22 }
    http  = { protocol = "tcp", port = 80 }
    https = { protocol = "tcp", port = 443 }
    http3 = { protocol = "udp", port = 443 }
  }

  security_group_id = aws_security_group.server.id
  description       = each.key
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = each.value.protocol
  from_port         = each.value.port
  to_port           = each.value.port
}

resource "aws_vpc_security_group_egress_rule" "all" {
  security_group_id = aws_security_group.server.id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
}

resource "aws_instance" "server" {
  ami                     = data.aws_ssm_parameter.ubuntu.insecure_value
  instance_type           = var.instance_type
  subnet_id               = data.aws_subnet.main.id
  vpc_security_group_ids  = [aws_security_group.server.id]
  key_name                = aws_key_pair.admin.key_name
  disable_api_termination = true
  user_data               = file("${path.module}/setup.sh")

  # The server has no IAM role: the services sign with the key in .env.
  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  root_block_device {
    volume_type = "gp3"
    volume_size = var.disk_gb
    encrypted   = true
  }

  tags = { Name = "hail-server" }

  # A newer Ubuntu image, an edited setup script or a different zone pick must
  # not replace or stop the running server. They apply to the next server.
  lifecycle {
    ignore_changes = [ami, user_data, subnet_id]
  }
}

resource "aws_eip" "server" {
  domain   = "vpc"
  instance = aws_instance.server.id
  tags     = { Name = "hail-server" }
}

output "public_ip" {
  description = "Point the api, mcp and tracking A records here, and set it as DEPLOY_SSH_HOST."
  value       = aws_eip.server.public_ip
}

output "instance_id" {
  description = "Read the SSH host key with: aws ec2 get-console-output --instance-id <id>."
  value       = aws_instance.server.id
}
