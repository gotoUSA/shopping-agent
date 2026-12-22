# The seed (shop image and database copy, sent from the PC) and the server's
# pg_dump files (D10). Deleted with everything in it by terraform destroy (D3).
resource "aws_s3_bucket" "data" {
  bucket_prefix = "${local.name}-"
  force_destroy = true
}

resource "aws_s3_bucket_public_access_block" "data" {
  bucket                  = aws_s3_bucket.data.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_object" "seed" {
  for_each    = toset(["shop-${var.shop_tag}.tar.gz", "shop.dump"])
  bucket      = aws_s3_bucket_public_access_block.data.bucket # only once it is closed
  key         = "seed/${each.key}"
  source      = "${path.module}/../deploy/seed/${each.key}"
  source_hash = filemd5("${path.module}/../deploy/seed/${each.key}")
}
