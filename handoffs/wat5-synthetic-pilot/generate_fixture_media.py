"""Generate synthetic PDF fixture locally; never upload the original bytes."""
import argparse
from hashlib import sha256
from pathlib import Path
from pypdf import PdfWriter
from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject

p = argparse.ArgumentParser()
p.add_argument("fresh_output_directory", type=Path)
args = p.parse_args()
root = args.fresh_output_directory
root.mkdir(parents=True, exist_ok=False)
writer = PdfWriter()
page = writer.add_blank_page(width=300, height=200)
font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                         NameObject("/Subtype"): NameObject("/Type1"),
                         NameObject("/BaseFont"): NameObject("/Helvetica")})
page[NameObject("/Resources")] = DictionaryObject({
    NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
stream = DecodedStreamObject()
stream.set_data(b"BT /F1 12 Tf 20 150 Td (Multa de R$ 2.375,19. Nao cumulativa.) Tj ET")
page[NameObject("/Contents")] = writer._add_object(stream)
first = root / "Contrato.pdf"
with first.open("xb") as out:
    writer.write(out)
data = first.read_bytes()
with (root / "Contrato-copia.pdf").open("xb") as out:
    out.write(data)
assert first.read_bytes() == (root / "Contrato-copia.pdf").read_bytes()
print("Synthetic PDF copies SHA-256: " + sha256(data).hexdigest())
