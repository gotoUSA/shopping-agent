data "aws_caller_identity" "current" {}

# --- the server ---------------------------------------------------------------

resource "aws_iam_role" "server" {
  name = "${local.name}-server"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "ec2.amazonaws.com" }
    }]
  })
}

resource "aws_iam_instance_profile" "server" {
  name = "${local.name}-server"
  role = aws_iam_role.server.name
}

# D6: lets the SSM agent take commands and sessions.
resource "aws_iam_role_policy_attachment" "ssm" {
  role       = aws_iam_role.server.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_role_policy" "server" {
  name = "secrets-and-backups"
  role = aws_iam_role.server.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "ReadSecrets" # D7
        Effect = "Allow"
        Action = "ssm:GetParametersByPath"
        Resource = [for path in [local.parameter_path, "${local.parameter_path}/*"] :
        "arn:aws:ssm:${var.region}:${data.aws_caller_identity.current.account_id}:parameter${path}"]
      },
      {
        Sid       = "DecryptSecrets"
        Effect    = "Allow"
        Action    = "kms:Decrypt"
        Resource  = "*" # AWS's own aws/ssm key has no fixed ARN; the condition narrows it
        Condition = { StringEquals = { "kms:ViaService" = "ssm.${var.region}.amazonaws.com" } }
      },
      {
        Sid      = "ReadSeedAndBackups"
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = ["${aws_s3_bucket.data.arn}/seed/*", "${aws_s3_bucket.data.arn}/backups/*"]
      },
      {
        Sid      = "FindNewestBackup"
        Effect   = "Allow"
        Action   = "s3:ListBucket"
        Resource = aws_s3_bucket.data.arn
      },
      {
        Sid      = "ReadCpuCredits" # drill E9; cannot be limited to one instance
        Effect   = "Allow"
        Action   = "cloudwatch:GetMetricStatistics"
        Resource = "*"
      },
      {
        Sid      = "WriteBackups" # and not delete them
        Effect   = "Allow"
        Action   = "s3:PutObject"
        Resource = "${aws_s3_bucket.data.arn}/backups/*"
      },
    ]
  })
}

# --- GitHub Actions (D8) --------------------------------------------------------

# No thumbprint: for GitHub, AWS checks the certificate against its own list.
resource "aws_iam_openid_connect_provider" "github" {
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}

resource "aws_iam_role" "deploy" {
  name = "${local.name}-deploy"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRoleWithWebIdentity"
      Principal = { Federated = aws_iam_openid_connect_provider.github.arn }
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub" = "${var.github_subject_prefix}:ref:refs/heads/master"
        }
      }
    }]
  })
}

# It can run this one command, not a shell. The tag is all it chooses.
resource "aws_ssm_document" "deploy" {
  name            = "${local.name}-deploy"
  document_type   = "Command"
  document_format = "JSON"
  content = jsonencode({
    schemaVersion = "2.2"
    description   = "Replace the agent and the demo page with another version (002 D8, D9)"
    parameters = {
      tag = { type = "String", description = "Image tag", allowedPattern = "^[0-9a-f]{12}$" }
    }
    mainSteps = [{
      action = "aws:runShellScript"
      name   = "update"
      inputs = {
        # Far more than a pull and twice 60 s take: a script that is killed here
        # could not go back to the old version.
        timeoutSeconds = "1800"
        runCommand     = ["exec /opt/shopping-agent/deploy/update.sh {{ tag }}"]
      }
    }]
  })
}

resource "aws_iam_role_policy" "deploy" {
  name = "update-the-server"
  role = aws_iam_role.deploy.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "ssm:SendCommand"
        Resource = [aws_ssm_document.deploy.arn, aws_instance.server.arn]
      },
      {
        Effect   = "Allow"
        Action   = ["ec2:DescribeInstances", "ssm:GetCommandInvocation"]
        Resource = "*" # neither can be limited to one resource
      },
    ]
  })
}
