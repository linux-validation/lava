# Copyright (C) 2026 Qualcomm Inc.
#
# SPDX-License-Identifier: GPL-2.0-or-later

from pathlib import Path

import pytest

from lava_scheduler_app.dbutils import validate_job
from lava_scheduler_app.schema import SubmissionException

SAMPLE = (
    Path(__file__).parent / "sample_jobs" / "qemu-pipeline-first-job.yaml"
).read_text(encoding="utf-8")
ORIGINAL_URL = "https://images.validation.linaro.org/kvm/standard/stretch-2.img.gz"
SECRET = "f00dfeedcafe"
PRESIGNED_URL = (
    "https://bucket.s3.amazonaws.com/image.img.gz?X-Amz-Algorithm=AWS4-HMAC-SHA256"
    "&X-Amz-Credential=ASIAEXAMPLE%2F20261215%2Fus-west-2%2Fs3%2Faws4_request"
    "&X-Amz-Expires=3600&X-Amz-SignedHeaders=host&X-Amz-Security-Token=EXAMPLE"
    "&X-Amz-Signature=" + SECRET
)
PATTERNS = ["X-Amz-Signature=", "X-Goog-Signature="]
QLI_PATTERN = (
    r"https://(qli-pr[a-z0-9-]*\.s3\.[a-z0-9-]+\.amazonaws\.com"
    r"|qli-prod-artifacts\.qualcomm\.com)/\S*[?&]X-Amz-(Credential|Security-Token|Signature)="
)
QLI_PRESIGNED_URL = (
    "https://qli-prd-example-gh-artifacts.s3.us-west-2.amazonaws.com/a/image.tar.gz"
    "?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential=ASIAEXAMPLE"
    "&X-Amz-Security-Token=EXAMPLE&X-Amz-Signature=" + SECRET
)


@pytest.mark.django_db
def test_no_patterns_by_default(settings):
    assert settings.JOB_DEFINITION_DENY_PATTERNS == []  # nosec
    validate_job(SAMPLE.replace(ORIGINAL_URL, PRESIGNED_URL))


def test_sample_has_the_url():
    assert ORIGINAL_URL in SAMPLE  # nosec


@pytest.mark.django_db
def test_presigned_url_refused(settings):
    settings.JOB_DEFINITION_DENY_PATTERNS = PATTERNS
    with pytest.raises(SubmissionException) as exc:
        validate_job(SAMPLE.replace(ORIGINAL_URL, PRESIGNED_URL))
    assert "X-Amz-Signature=" in str(exc.value)  # nosec
    # the secret is not quoted back
    assert SECRET not in str(exc.value)  # nosec


@pytest.mark.django_db
def test_match_in_a_comment_refused(settings):
    settings.JOB_DEFINITION_DENY_PATTERNS = PATTERNS
    with pytest.raises(SubmissionException):
        validate_job(SAMPLE + "\n# " + PRESIGNED_URL + "\n")


@pytest.mark.django_db
def test_other_urls_allowed(settings):
    settings.JOB_DEFINITION_DENY_PATTERNS = PATTERNS
    validate_job(SAMPLE)


@pytest.mark.django_db
def test_invalid_pattern(settings):
    settings.JOB_DEFINITION_DENY_PATTERNS = ["("]
    with pytest.raises(SubmissionException) as exc:
        validate_job(SAMPLE)
    assert "Invalid JOB_DEFINITION_DENY_PATTERNS" in str(exc.value)  # nosec


@pytest.mark.django_db
def test_artifact_store_pattern(settings):
    settings.JOB_DEFINITION_DENY_PATTERNS = [QLI_PATTERN]
    with pytest.raises(SubmissionException):
        validate_job(SAMPLE.replace(ORIGINAL_URL, QLI_PRESIGNED_URL))
    # presigned elsewhere, and plain URLs to the store, are not refused
    validate_job(SAMPLE.replace(ORIGINAL_URL, PRESIGNED_URL))
    validate_job(
        SAMPLE.replace(
            ORIGINAL_URL, "https://qli-prod-artifacts.qualcomm.com/a/image.tar.gz"
        )
    )


@pytest.mark.django_db
def test_private_jobs_allowed(settings):
    settings.JOB_DEFINITION_DENY_PATTERNS = PATTERNS
    job = SAMPLE.replace(ORIGINAL_URL, PRESIGNED_URL)
    assert "visibility: public" in job  # nosec
    validate_job(job.replace("visibility: public", "visibility: personal"))
    validate_job(job.replace("visibility: public", "visibility:\n  group:\n  - lab"))
