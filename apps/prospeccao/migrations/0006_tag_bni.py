"""Cria a tag inicial "BNI" (vermelha) do CRM."""
from django.db import migrations


def criar(apps, schema_editor):
    apps.get_model("prospeccao", "TagCRM").objects.get_or_create(nome="BNI", defaults={"cor": "vermelho"})


class Migration(migrations.Migration):
    dependencies = [("prospeccao", "0005_tagcrm")]
    # Sem remoção no retorno: a tag pode já estar em uso.
    operations = [migrations.RunPython(criar, migrations.RunPython.noop)]
