"""VML relationship attribute helpers."""

from docx.oxml.ns import qn

VML_R_ID = qn("r:id")
VML_O_RELID = "{urn:schemas-microsoft-com:office:office}relid"


def vml_relationship_id(element) -> str | None:
    """Return a VML image relationship id from r:id or o:relid."""
    if element is None:
        return None
    return element.get(VML_R_ID) or element.get(VML_O_RELID)
