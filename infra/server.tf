# Amazon's own pointer to the newest Amazon Linux 2023 image. It has the SSM agent
# and the AWS CLI, so nothing has to be opened or copied in to reach the server (D6).
data "aws_ssm_parameter" "al2023" {
  name = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64"
}

# Its own address, so that the host name is known before the server starts.
resource "aws_eip" "server" {
  domain = "vpc"
}

locals {
  site_address = var.site_address != "" ? var.site_address : "${replace(aws_eip.server.public_ip, ".", "-")}.sslip.io"
}

# D5: 80 and 443, nothing else. No SSH (D6). In the account's default VPC.
resource "aws_security_group" "server" {
  name        = local.name
  description = "HTTP and HTTPS in, anything out"
}

resource "aws_vpc_security_group_ingress_rule" "web" {
  for_each          = toset(["80", "443"])
  security_group_id = aws_security_group.server.id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "tcp"
  from_port         = tonumber(each.key)
  to_port           = tonumber(each.key)
}

resource "aws_vpc_security_group_egress_rule" "all" {
  security_group_id = aws_security_group.server.id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
}

resource "aws_instance" "server" {
  ami                    = data.aws_ssm_parameter.al2023.value
  instance_type          = "t3.small" # D1
  iam_instance_profile   = aws_iam_instance_profile.server.name
  vpc_security_group_ids = [aws_security_group.server.id]

  # D2: slower instead of more expensive once the credits are gone.
  credit_specification {
    cpu_credits = "standard"
  }

  # D3: powering off deletes the server. The timer in user_data.sh.tftpl does it.
  instance_initiated_shutdown_behavior = "terminate"

  root_block_device {
    volume_type           = "gp3"
    volume_size           = 30
    encrypted             = true
    delete_on_termination = true
  }

  # One hop: the containers cannot reach the server's own AWS credentials.
  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  # Names and addresses only. Whatever is here ends up in the state file (D7).
  user_data = templatefile("${path.module}/user_data.sh.tftpl", {
    lifetime_days  = var.lifetime_days
    repository     = var.github_repository
    commit         = var.commit
    region         = var.region
    bucket         = aws_s3_bucket.data.bucket
    parameter_path = local.parameter_path
    site_address   = local.site_address
    server_ip      = aws_eip.server.public_ip
    agent_image    = "ghcr.io/${lower(var.github_repository)}"
    agent_tag      = substr(var.commit, 0, 12)
    shop_tag       = var.shop_tag
  })

  tags        = { Name = local.name }
  volume_tags = { Name = local.name, Project = local.name }

  lifecycle {
    ignore_changes = [ami, user_data] # a newer image or commit must not restart the server
  }

  # Everything the first start reads has to be there before it.
  depends_on = [aws_s3_object.seed, aws_iam_role_policy.server, aws_iam_role_policy_attachment.ssm]
}

resource "aws_eip_association" "server" {
  allocation_id = aws_eip.server.id
  instance_id   = aws_instance.server.id
}
