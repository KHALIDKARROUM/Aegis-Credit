import json

from cryptography.fernet import Fernet, MultiFernet
from django.conf import settings
from django.db import migrations

import app.fields


PROTECTED_COLUMNS = {
    "AssessmentCase": {
        "application_data": True, "explanation_rows": True, "warnings": True,
        "reviewer_notes": False, "override_reason": False,
    },
    "BatchAssessment": {"results": True},
}


def convert_existing_values(apps, schema_editor, *, decrypt=False):
    """Read raw historical columns without invoking current field decryption."""
    cipher = MultiFernet([Fernet(key.encode("ascii")) for key in settings.FIELD_ENCRYPTION_KEYS])
    quote = schema_editor.connection.ops.quote_name
    for model_name, columns in PROTECTED_COLUMNS.items():
        model = apps.get_model("app", model_name)
        table = quote(model._meta.db_table)
        pk = quote(model._meta.pk.column)
        names = [quote(model._meta.get_field(name).column) for name in columns]
        with schema_editor.connection.cursor() as reader:
            reader.execute(f"SELECT {pk}, {', '.join(names)} FROM {table}")
            while rows := reader.fetchmany(200):
                for row in rows:
                    values = []
                    for raw, is_json in zip(row[1:], columns.values(), strict=True):
                        if decrypt:
                            value = cipher.decrypt(str(raw).encode("ascii")).decode("utf-8")
                        else:
                            if is_json:
                                value = json.loads(raw) if isinstance(raw, str) else raw
                                value = json.dumps(value, sort_keys=True, separators=(",", ":"))
                            else:
                                value = str(raw or "")
                            value = cipher.encrypt(value.encode("utf-8")).decode("ascii")
                        values.append(value)
                    assignments = ', '.join(f"{name} = %s" for name in names)
                    with schema_editor.connection.cursor() as writer:
                        writer.execute(f"UPDATE {table} SET {assignments} WHERE {pk} = %s", [*values, row[0]])


def reencrypt_existing_values(apps, schema_editor):
    convert_existing_values(apps, schema_editor)


def restore_plaintext_values(apps, schema_editor):
    convert_existing_values(apps, schema_editor, decrypt=True)


class Migration(migrations.Migration):
    dependencies = [("app", "0004_assessmentcase_legal_hold")]

    operations = [
        migrations.AlterField(
            model_name="assessmentcase",
            name="application_data",
            field=app.fields.EncryptedJSONField(default=dict),
        ),
        migrations.AlterField(
            model_name="assessmentcase",
            name="explanation_rows",
            field=app.fields.EncryptedJSONField(default=list),
        ),
        migrations.AlterField(
            model_name="assessmentcase",
            name="reviewer_notes",
            field=app.fields.EncryptedTextField(blank=True),
        ),
        migrations.AlterField(
            model_name="assessmentcase",
            name="warnings",
            field=app.fields.EncryptedJSONField(default=list),
        ),
        migrations.AlterField(
            model_name="assessmentcase",
            name="override_reason",
            field=app.fields.EncryptedTextField(blank=True),
        ),
        migrations.AlterField(
            model_name="batchassessment",
            name="results",
            field=app.fields.EncryptedJSONField(default=list),
        ),
        migrations.RunPython(reencrypt_existing_values, restore_plaintext_values),
    ]
