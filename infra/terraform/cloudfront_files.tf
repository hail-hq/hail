# Optional CDN for knowledge files: readers far from the bucket's region get
# them from a nearby edge. Created only when files_cdn_public_key is set;
# without it the API hands out presigned S3 URLs.
#
# Three things keep the files private:
# - every request needs a URL signed by the API (trusted key group), checked on
#   each request, also when the edge already holds the file;
# - the bucket policy lets this distribution read knowledge-documents/ only, so
#   nothing else in the bucket can be read through it;
# - the query string is part of the signature and of the cache key.

variable "files_cdn_public_key" {
  description = "PEM public key that checks signed links to knowledge files. Empty: no CloudFront distribution. Terragrunt derives it from HAIL_FILES_CDN_PRIVATE_KEY, so the private key never enters the state."
  type        = string
  default     = ""
}

locals {
  files_cdn_count = trimspace(var.files_cdn_public_key) == "" ? 0 : 1
}

resource "aws_cloudfront_public_key" "files" {
  count       = local.files_cdn_count
  name_prefix = "${var.name_prefix}-files-"
  # CloudFront stores the key with one newline at the end.
  encoded_key = "${trimspace(var.files_cdn_public_key)}\n"

  # A key cannot be deleted while the group lists it: on a key change, add the
  # new one, point the group at it, then delete the old one.
  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_cloudfront_key_group" "files" {
  count = local.files_cdn_count
  name  = "${var.name_prefix}-files"
  items = [aws_cloudfront_public_key.files[0].id]
}

resource "aws_cloudfront_origin_access_control" "files" {
  count                             = local.files_cdn_count
  name                              = "${var.name_prefix}-files"
  origin_access_control_origin_type = "s3"
  signing_behavior                  = "always"
  signing_protocol                  = "sigv4"
}

# What is in the cache key also goes to S3. S3 answers CORS itself from the
# bucket's own rule (s3_mail.tf), so there is one list of origins, and the
# response-* parameters set the type and the file name as on a presigned URL.
resource "aws_cloudfront_cache_policy" "files" {
  count       = local.files_cdn_count
  name        = "${var.name_prefix}-files"
  min_ttl     = 0
  default_ttl = 3600
  max_ttl     = 3600

  parameters_in_cache_key_and_forwarded_to_origin {
    # No compression: byte ranges count bytes of the file as stored.
    enable_accept_encoding_brotli = false
    enable_accept_encoding_gzip   = false
    cookies_config {
      cookie_behavior = "none"
    }
    headers_config {
      header_behavior = "whitelist"
      headers {
        items = ["Origin", "Access-Control-Request-Headers", "Access-Control-Request-Method"]
      }
    }
    query_strings_config {
      query_string_behavior = "whitelist"
      query_strings {
        items = ["response-content-disposition", "response-content-type"]
      }
    }
  }
}

# Browsers and proxies keep no copy. This changes only what the viewer gets:
# the edge caches by the policy above.
resource "aws_cloudfront_response_headers_policy" "files" {
  count = local.files_cdn_count
  name  = "${var.name_prefix}-files"

  custom_headers_config {
    items {
      header   = "Cache-Control"
      value    = "no-store"
      override = true
    }
  }
}

resource "aws_cloudfront_distribution" "files" {
  count           = local.files_cdn_count
  comment         = "${var.name_prefix} knowledge files"
  enabled         = true
  is_ipv6_enabled = true
  http_version    = "http2and3"
  price_class     = "PriceClass_All"

  origin {
    origin_id                = "knowledge-files"
    domain_name              = aws_s3_bucket.inbound.bucket_regional_domain_name
    origin_access_control_id = aws_cloudfront_origin_access_control.files[0].id
  }

  default_cache_behavior {
    target_origin_id           = "knowledge-files"
    allowed_methods            = ["GET", "HEAD", "OPTIONS"]
    cached_methods             = ["GET", "HEAD"]
    compress                   = false
    viewer_protocol_policy     = "https-only"
    trusted_key_groups         = [aws_cloudfront_key_group.files[0].id]
    cache_policy_id            = aws_cloudfront_cache_policy.files[0].id
    response_headers_policy_id = aws_cloudfront_response_headers_policy.files[0].id
  }

  restrictions {
    geo_restriction {
      restriction_type = "none"
    }
  }

  viewer_certificate {
    cloudfront_default_certificate = true
  }
}

output "files_cdn_domain" {
  description = "Paste into .env as HAIL_FILES_CDN_DOMAIN. Empty without the CDN."
  value       = one(aws_cloudfront_distribution.files[*].domain_name)
}

output "files_cdn_key_pair_id" {
  description = "Paste into .env as HAIL_FILES_CDN_KEY_PAIR_ID. Empty without the CDN."
  value       = one(aws_cloudfront_public_key.files[*].id)
}
