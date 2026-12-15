import subprocess

import pytest

from senti.kinds import kind_of
from senti.packs.obp import api_docs

V400 = '''
  resourceDocs += ResourceDoc(
    getTransactionAttributeById,
    implementedInApiVersion,
    nameOf(getTransactionAttributeById),
    "GET",
    "/banks/BANK_ID/accounts/ACCOUNT_ID/transactions/TRANSACTION_ID/attributes/ATTRIBUTE_ID",
    "Get Transaction Attribute By Id",
    s"""..."""
  )
  resourceDocs += ResourceDoc(null, implementedInApiVersion, nameOf(deleteCustomerAttribute), "DELETE",
    "/banks/BANK_ID/customers/attributes/CUSTOMER_ATTRIBUTE_ID", "Delete Customer Attribute", "")
  resourceDocs += ResourceDoc(null, implementedInApiVersion, nameOf(root), "GET", "/root", "Root", "")
'''
V510 = '''resourceDocs += ResourceDoc(null, implementedInApiVersion, nameOf(getBank), "GET", "/banks/BANK_ID", "Get Bank", "")'''


@pytest.fixture
def source(tmp_path):
    folder = tmp_path / api_docs.API_FOLDER
    (folder / "v4_0_0").mkdir(parents=True)
    (folder / "v5_1_0").mkdir()
    (folder / "v4_0_0" / "Http4s400.scala").write_text(V400)
    (folder / "v5_1_0" / "Http4s510.scala").write_text(V510)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    api_docs._cache.clear()
    api_docs._looked.clear()
    return str(tmp_path)


def finding(title, evidence="", files=()):
    return {"title": title, "evidence": evidence, "files": list(files)}


def test_the_title_names_the_endpoint_by_summary_and_version_and_shows_its_full_path_and_link(source):
    found = api_docs.links(source, finding("Get Transaction Attribute By Id (v4.0.0) returns any bank's attribute",
                                           "Like deleteCustomerAttribute, it does not compare the bank."), "http://explorer/")
    assert [(e["verb"], e["path"], e["in_title"]) for e in found] == [
        ("GET", "/obp/v4.0.0/banks/BANK_ID/accounts/ACCOUNT_ID/transactions/TRANSACTION_ID/attributes/ATTRIBUTE_ID", True),
        ("DELETE", "/obp/v4.0.0/banks/BANK_ID/customers/attributes/CUSTOMER_ATTRIBUTE_ID", False)]
    assert found[0]["url"] == "http://explorer/operationid/OBPv4.0.0-getTransactionAttributeById?version=OBPv4.0.0"


def test_an_operation_id_a_full_path_or_a_files_version_find_the_endpoint(source):
    assert [e["operation_id"] for e in api_docs.links(source, finding("OBPv5.1.0-getBank leaks"), "")] == ["OBPv5.1.0-getBank"]
    assert [e["operation_id"] for e in api_docs.links(source, finding("GET /obp/v5.1.0/banks/BANK_ID leaks"), "")] == ["OBPv5.1.0-getBank"]
    named = finding("The endpoint leaks", "getBank (GET /banks/BANK_ID) returns it", ["obp-api/src/main/scala/code/api/v5_1_0/Http4s510.scala:9"])
    assert [e["operation_id"] for e in api_docs.links(source, named, "")] == ["OBPv5.1.0-getBank"]


def test_without_a_version_a_method_call_or_a_one_word_summary_nothing_is_named(source):
    assert api_docs.links(source, finding("getBank (GET /banks/BANK_ID) leaks"), "") == []  # which version?
    assert api_docs.links(source, finding("v5.1.0 calls NewStyle.function.getBank"), "") == []
    assert api_docs.links(source, finding("Root (v4.0.0) is slow"), "") == []


def test_without_the_explorers_address_the_endpoints_are_shown_without_links(source):
    assert api_docs.links(source, finding("OBPv5.1.0-getBank"), "")[0]["url"] is None


def test_only_obp_api_knows_its_endpoints():
    assert kind_of("obp-api").endpoints is api_docs.links
    assert kind_of("sveltekit").endpoints is None
