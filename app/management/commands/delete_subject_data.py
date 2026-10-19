from __future__ import annotations

import io
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from app import services
from app.models import (
    AssessmentCase,
    BatchAssessment,
    BatchRow,
    DataDeletionReceipt,
    PredictionAudit,
)


class Command(BaseCommand):
    help = "Permanently delete retained data for an applicant reference (data-subject request)."

    def add_arguments(self, parser):
        parser.add_argument("--applicant-reference", required=True)
        parser.add_argument("--requested-by", required=True)
        parser.add_argument("--confirm", action="store_true")

    @transaction.atomic
    def handle(self, *args, **options):
        reference = options["applicant_reference"].strip()
        if not reference:
            raise CommandError("--applicant-reference must not be blank.")
        if not options["requested_by"].strip():
            raise CommandError("--requested-by must not be blank.")
        digests = services.reference_digests(reference)
        digest = digests[0]
        # Workers also lock their batch before creating a case/row. Lock batches
        # first so deletion sees every committed score and can revoke stale frames.
        batch_ids = list(BatchAssessment.objects.select_for_update().order_by("id").values_list("id", flat=True))
        matched_cases = list(AssessmentCase.objects.select_for_update().filter(applicant_reference_digest__in=digests).order_by("id"))
        if any(case.legal_hold for case in matched_cases):
            raise CommandError(
                "Deletion is blocked because at least one matching case is under legal hold."
            )
        case_ids = {str(case.id) for case in matched_cases}
        cases = AssessmentCase.objects.filter(id__in=[case.id for case in matched_cases])
        case_request_keys = [(case.idempotency_namespace, case.request_id) for case in matched_cases]
        # A UUID is only unique inside its idempotency namespace.  Matching on
        # request_id alone could erase another API client's otherwise unrelated
        # audit record when both clients supplied the same UUID.
        audit_scope = Q(case__in=cases)
        for namespace, request_id in case_request_keys:
            audit_scope |= Q(
                idempotency_namespace=namespace,
                request_id=request_id,
            )
        audits = PredictionAudit.objects.filter(audit_scope).distinct()
        plans = []
        for batch_id in batch_ids:
            batch = BatchAssessment.objects.get(id=batch_id)
            row_numbers = set(batch.rows.filter(
                Q(reference_digest__in=digests) | Q(case__in=cases)
            ).values_list("row_number", flat=True))
            frame = None
            if batch.upload_payload or batch.input_file:
                try:
                    if batch.upload_payload:
                        upload = io.BytesIO(batch.upload_payload)
                        upload.name = batch.file_name
                        frame = services.read_batch_upload(upload)
                    else:
                        with batch.input_file.open("rb") as upload:
                            frame = services.read_batch_upload(upload)
                except (OSError, ValueError) as exc:
                    raise CommandError(
                        f"Cannot inspect the retained upload for batch {batch.id}. "
                        "Resolve this upload before deletion; no records were deleted."
                    ) from exc
                matches = frame["applicant_reference"].astype(str).str.strip().str.casefold().eq(reference.casefold())
                row_numbers.update(int(index) + 2 for index in frame.index[matches])
            legacy_matches = [index for index, row in enumerate(batch.results) if (
                str(row.get("applicant_reference", "")).strip().casefold() == reference.casefold()
                or str(row.get("case_id", "")) in case_ids
            )]
            if row_numbers or legacy_matches:
                if batch.rows.filter(row_number__in=row_numbers, case__legal_hold=True).exists():
                    raise CommandError("Deletion is blocked because a matching batch row is under legal hold.")
                plans.append((batch_id, row_numbers, legacy_matches))
        counts = {
            "cases": cases.count(),
            "audits": audits.count(),
            "batch_rows": sum(len(rows) + len(legacy) for _, rows, legacy in plans),
        }
        self.stdout.write(", ".join(f"{name}={count}" for name, count in counts.items()))
        if not options["confirm"]:
            self.stdout.write("Dry run only. Verify the request and add --confirm to erase data.")
            return
        deleted_audits = audits.count()
        deleted_cases = cases.count()
        redacted_rows = 0
        audits.delete()
        errors = ["Applicant data removed under an authorized data-subject request."]
        for batch_id, row_numbers, legacy_matches in plans:
            batch = BatchAssessment.objects.get(id=batch_id)
            for number in sorted(row_numbers):
                BatchRow.objects.update_or_create(
                    batch=batch, row_number=number,
                    defaults={"applicant_reference": "", "reference_digest": "", "status": BatchRow.Status.REDACTED,
                              "case": None, "result": {}, "warnings": [], "errors": errors},
                )
                redacted_rows += 1
            for index in legacy_matches:
                batch.results[index] = {
                    "row": batch.results[index].get("row"), "applicant_reference": "",
                    "status": "redacted", "warnings": [], "errors": errors,
                }
            redacted_rows += len(legacy_matches)
            if batch.upload_payload or batch.input_file:
                if batch.upload_payload:
                    upload = io.BytesIO(batch.upload_payload)
                    upload.name = batch.file_name
                    frame = services.read_batch_upload(upload)
                else:
                    with batch.input_file.open("rb") as upload:
                        frame = services.read_batch_upload(upload)
                frame = frame.astype(object)
                for number in row_numbers:
                    if number - 2 in frame.index:
                        frame.loc[number - 2, :] = ""
                batch.upload_payload = frame.to_csv(index=False, lineterminator="\n").encode("utf-8")
                batch.file_name = Path(batch.file_name).stem + ".csv"
                if batch.input_file:
                    storage, name = batch.input_file.storage, batch.input_file.name
                    transaction.on_commit(lambda storage=storage, name=name: storage.delete(name))
                    batch.input_file = ""
            # An old worker may still hold the original frame in memory. Its
            # next row transaction must fail the lease check before persisting.
            batch.worker_token = None
            batch.error_message = ""
            if batch.status == BatchAssessment.Status.PROCESSING:
                batch.status = BatchAssessment.Status.PENDING
                batch.heartbeat_at = None
            batch.valid_rows = batch.rows.filter(status=BatchRow.Status.SCORED).count()
            batch.invalid_rows = batch.rows.filter(status__in=[BatchRow.Status.INVALID, BatchRow.Status.FAILED]).count()
            batch.save(update_fields=["results", "upload_payload", "input_file", "file_name", "worker_token", "status", "heartbeat_at", "valid_rows", "invalid_rows", "error_message"])
        cases.delete()
        DataDeletionReceipt.objects.create(
            reference_digest=digest,
            requested_by=options["requested_by"].strip(),
            deleted_cases=deleted_cases,
            deleted_audits=deleted_audits,
            redacted_batch_rows=redacted_rows,
            notes="Completed through delete_subject_data management command.",
        )
        self.stdout.write(self.style.SUCCESS("Data-subject deletion completed."))
