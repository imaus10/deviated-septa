resource "aws_iam_openid_connect_provider" "github" {
  count = var.environment == "prod" ? 1 : 0

  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
  tags           = local.tags
}

data "aws_iam_policy_document" "github_deploy_assume_role" {
  count = var.environment == "prod" ? 1 : 0

  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRoleWithWebIdentity"]

    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.github[0].arn]
    }

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }

    condition {
      test     = "StringLike"
      variable = "token.actions.githubusercontent.com:sub"
      values   = ["repo:${var.github_repository}:environment:production"]
    }
  }
}

resource "aws_iam_role" "github_deploy" {
  count = var.environment == "prod" ? 1 : 0

  name               = "septa-deploy-github-${var.environment}"
  assume_role_policy = data.aws_iam_policy_document.github_deploy_assume_role[0].json
  tags               = local.tags
}

resource "aws_iam_role_policy" "github_deploy_releases" {
  count = var.environment == "prod" ? 1 : 0

  name = "deviated-septa-${var.environment}-releases-upload"
  role = aws_iam_role.github_deploy[0].id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["s3:PutObject"]
        Resource = "${aws_s3_bucket.this.arn}/releases/*"
      }
    ]
  })
}
