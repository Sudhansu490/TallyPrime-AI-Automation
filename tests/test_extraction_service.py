"""Extraction service with a fake LLM. SYNTHETIC data only."""

import json

import pytest

from extraction_fakes import (
    BUYER_GSTIN, SUPPLIER_GSTIN, FakeLlm, field, invoice_pages, invoice_reply, statement_page1_reply,
    statement_page2_reply, statement_pages,
)
from tally_automation.db.models import DocumentType
from tally_automation.extraction.llm import LlmError
from tally_automation.extraction.parsing import Status
from tally_automation.extraction.prompts import PROMPT_VERSION
from tally_automation.extraction.reply_store import ReplyStore
from tally_automation.extraction.schemas import llm_json_schema
from tally_automation.extraction.service import ExtractionError, PageInput, extract_document

INVOICE = DocumentType.PURCHASE_INVOICE
STATEMENT = DocumentType.BANK_STATEMENT


def run(pages, document_type, llm, pages_per_call=3):
    return extract_document(pages, document_type, llm, pages_per_call=pages_per_call, low_confidence=0.8)


def test_llm_schema_is_strict_everywhere() -> None:
    def walk(node):
        if isinstance(node, dict):
            if node.get("type") == "object":
                assert node["additionalProperties"] is False
                assert sorted(node["required"]) == sorted(node["properties"])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
    for document_type in DocumentType:
        walk(llm_json_schema(document_type))


def test_invoice_happy_path() -> None:
    llm = FakeLlm(invoice_reply())
    result = run(invoice_pages(), INVOICE, llm)
    h = result.header
    assert h["supplier_gstin"].value == SUPPLIER_GSTIN and h["supplier_gstin"].status is Status.VALID
    assert h["buyer_gstin"].value == BUYER_GSTIN
    assert (h["grand_total"].raw, h["grand_total"].value) == ("1,180.00", "1180.00")
    assert h["invoice_date"].value == "2026-04-01" and h["invoice_date"].method == "extracted"
    assert h["due_date"].status is Status.MISSING and h["due_date"].confidence is None
    assert h["total_igst"].status is Status.MISSING  # not printed separately: stays null, never summed
    [row] = result.rows
    assert row.fields["igst_rate"].value == "18" and row.fields["taxable_amount"].value == "1000.00"
    assert row.fields["discount"].status is Status.MISSING
    assert result.document_check_issues == []
    assert (result.calls, result.prompt_version, result.provider) == (1, PROMPT_VERSION, "fake")
    request = llm.requests[0]
    assert "=== Page 1 ===" in request["user"] and "never" in request["system"].lower()
    assert request["schema"]["properties"]["invoice"]["required"][0] == "supplier_name"


def test_value_not_in_document_is_invalid() -> None:
    reply = invoice_reply(header={"grand_total": field("1,280.00", "Grand Total 1,280.00")})
    result = run(invoice_pages(), INVOICE, FakeLlm(reply))
    total = result.header["grand_total"]
    assert total.status is Status.INVALID
    assert {"value_not_in_document", "evidence_not_found"} <= set(total.flags)
    assert total.value == "1280.00"  # parsed, but marked unusable; never silently replaced


def test_evidence_must_contain_value() -> None:
    reply = invoice_reply(header={"invoice_number": field("SYN-0001", "Synthetic Widget 8471")})
    number = run(invoice_pages(), INVOICE, FakeLlm(reply)).header["invoice_number"]
    assert number.status is Status.WARNING and "value_not_in_evidence" in number.flags


def test_low_confidence_flagged() -> None:
    reply = invoice_reply(header={"invoice_number": field("SYN-0001", "Invoice No: SYN-0001", confidence=0.5)})
    number = run(invoice_pages(), INVOICE, FakeLlm(reply)).header["invoice_number"]
    assert number.status is Status.WARNING and "low_confidence" in number.flags


def test_low_ocr_confidence_line_flagged() -> None:
    pages = [PageInput(1, invoice_pages()[0].text, from_ocr=True,
                       low_confidence_ocr_lines=("Grand Total 1,180.00",))]
    total = run(pages, INVOICE, FakeLlm(invoice_reply())).header["grand_total"]
    assert "low_ocr_confidence" in total.flags and total.status is Status.WARNING


def test_ambiguous_amount_kept_raw_and_invalid() -> None:
    pages = [PageInput(1, invoice_pages()[0].text.replace("Grand Total 1,180.00", "Grand Total 1.180.00"))]
    reply = invoice_reply(header={"grand_total": field("1.180.00", "Grand Total 1.180.00")})
    total = run(pages, INVOICE, FakeLlm(reply)).header["grand_total"]
    assert (total.raw, total.value, total.status) == ("1.180.00", None, Status.INVALID)
    assert "format_invalid" in total.flags


def test_required_missing_flagged() -> None:
    reply = invoice_reply(header={"invoice_number": field(None)})
    number = run(invoice_pages(), INVOICE, FakeLlm(reply)).header["invoice_number"]
    assert number.status is Status.MISSING and "required_missing" in number.flags


def test_wrong_document_type_reported() -> None:
    reply = invoice_reply(expected=False, reason="This is a bank statement.")
    result = run(invoice_pages(), INVOICE, FakeLlm(reply))
    assert result.document_check_issues == ["Pages 1-1: This is a bank statement."]


def test_statement_batches_are_merged_in_order() -> None:
    llm = FakeLlm(statement_page1_reply(), statement_page2_reply())
    result = run(statement_pages(), STATEMENT, llm, pages_per_call=1)
    assert result.calls == 2 and "page 2 of 2" in llm.requests[1]["user"]
    h = result.header
    assert h["account_number"].value == "123456789012"
    assert h["opening_balance"].value == "10000.00" and h["closing_balance"].value == "7500.00"
    assert h["closing_balance"].page == 2
    assert "conflict" not in h["bank_name"].flags  # same value on both pages
    debit, credit = result.rows
    assert (debit.fields["debit"].value, debit.fields["credit"].status) == ("5000.00", Status.MISSING)
    assert (credit.fields["credit"].value, credit.page) == ("2500.00", 2)
    assert credit.fields["txn_date"].value == "2026-04-05"


def test_conflicting_values_across_batches_flagged() -> None:
    page2 = json.loads(statement_page2_reply())
    page2["statement"]["ifsc"] = field("SYNB0009999", "IFSC SYNB0009999", page=2)
    pages = [PageInput(1, statement_pages()[0].text), PageInput(2, statement_pages()[1].text + "\nIFSC SYNB0009999")]
    result = run(pages, STATEMENT, FakeLlm(statement_page1_reply(), json.dumps(page2)), pages_per_call=1)
    ifsc = result.header["ifsc"]
    assert ifsc.value == "SYNB0001234" and ifsc.alternatives == ["SYNB0009999"]
    assert "conflict" in ifsc.flags and ifsc.status is Status.WARNING


def test_header_values_without_their_label_do_not_count() -> None:
    # A page without the account header: the model offers a narration's reference as "account number".
    page2 = json.loads(statement_page2_reply())
    page2["statement"]["account_number"] = field("999988887777", "NEFT-SYNB999988887777-SYNTHETIC", page=2)
    page2["statement"]["opening_balance"] = field("55,555.00", "55,555.00", page=2)
    page1 = json.loads(statement_page1_reply())
    page1["statement"]["opening_balance"] = field("55,555.00", "55,555.00", page=1)
    text2 = statement_pages()[1].text + "\nNEFT-SYNB999988887777-SYNTHETIC\n55,555.00"
    pages = [PageInput(1, statement_pages()[0].text + "\n55,555.00"), PageInput(2, text2)]
    result = run(pages, STATEMENT, FakeLlm(json.dumps(page1), json.dumps(page2)), pages_per_call=1)
    account = result.header["account_number"]
    assert account.value == "123456789012" and "conflict" not in account.flags
    # An "opening balance" printed without its label is not used.
    assert result.header["opening_balance"].raw is None


def test_invalid_json_retried_once_then_accepted() -> None:
    llm = FakeLlm("{not json", invoice_reply())
    result = run(invoice_pages(), INVOICE, llm)
    assert result.calls == 2 and result.header["invoice_number"].value == "SYN-0001"


@pytest.mark.parametrize("bad", [
    "{not json",
    json.dumps({"document_check": {"is_expected_type": True, "reason": None}}),  # missing keys
    invoice_reply()[:-1] + ', "extra": 1}',  # unexpected key
    invoice_reply().replace('"confidence": 0.97', '"confidence": 7', 1),  # out of range
])
def test_invalid_replies_are_never_accepted(bad: str) -> None:
    # Retried, then sent in smaller parts: still never accepted.
    with pytest.raises(ExtractionError, match="did not match the required schema"):
        run(invoice_pages(), INVOICE, FakeLlm(*[bad] * 40))


def test_truncated_output_is_split_and_fails_only_when_parts_are_still_cut_off() -> None:
    llm = FakeLlm(*[invoice_reply()] * 20, finish_reason="length")
    with pytest.raises(ExtractionError, match="cut off"):
        run(invoice_pages(), INVOICE, llm)
    assert len(llm.requests) > 1                     # the page was halved before giving up


def test_llm_errors_fail_cleanly() -> None:
    with pytest.raises(ExtractionError, match="LLM request failed: synthetic outage"):
        run(invoice_pages(), INVOICE, FakeLlm(LlmError("synthetic outage", kind="transient")))


def test_no_text_fails() -> None:
    with pytest.raises(ExtractionError, match="no text"):
        run([PageInput(1, "   ")], INVOICE, FakeLlm())


def test_provider_schema_rejection_is_retried_once() -> None:
    rejected = LlmError("Groq rejected the reply as not matching the schema", kind="invalid_output")
    result = run(invoice_pages(), INVOICE, FakeLlm(rejected, invoice_reply()))
    assert result.calls == 2 and result.header["grand_total"].value == "1180.00"
    with pytest.raises(ExtractionError, match="did not match the required schema"):
        run(invoice_pages(), INVOICE, FakeLlm(*[rejected] * 40))


def test_a_reply_rejected_twice_is_retried_with_one_page_per_request() -> None:
    rejected = LlmError("Groq rejected the reply as not matching the schema", kind="invalid_output")
    llm = FakeLlm(rejected, rejected, statement_page1_reply(), statement_page2_reply())
    result = run(statement_pages(), STATEMENT, llm, pages_per_call=2)
    assert len(llm.requests) == 4 and len(result.rows) == 2
    assert "=== Page 1 ===" in llm.requests[2]["user"] and "=== Page 2 ===" not in llm.requests[2]["user"]


def test_rows_array_is_described_for_the_model() -> None:
    schema = llm_json_schema(INVOICE)
    assert schema["properties"]["line_items"]["description"].startswith("JSON array")
    assert "line item" in schema["properties"]["line_items"]["description"]


def empty_statement_reply() -> str:
    body = json.loads(statement_page1_reply())
    body["transactions"] = []
    return json.dumps(body)


def test_empty_transaction_list_is_retried_once_when_text_has_dated_amounts() -> None:
    llm = FakeLlm(empty_statement_reply(), statement_page1_reply())
    result = run(statement_pages()[:1], STATEMENT, llm)
    assert result.calls == 2 and len(result.rows) == 1
    assert "Note: this text has 1 line(s) containing both a date and an amount" in llm.requests[1]["user"]
    assert result.document_check_issues == []


def test_empty_transaction_list_twice_is_reported_not_retried_forever() -> None:
    llm = FakeLlm(empty_statement_reply(), empty_statement_reply())
    result = run(statement_pages()[:1], STATEMENT, llm)
    assert result.calls == 2 and result.rows == []
    assert result.document_check_issues == ["No transactions were found."]


def test_empty_retry_keeps_the_malformed_reply_retry() -> None:
    llm = FakeLlm(empty_statement_reply(), "{not json", statement_page1_reply())
    result = run(statement_pages()[:1], STATEMENT, llm)
    assert result.calls == 3 and len(result.rows) == 1


def test_statement_without_dated_amounts_is_not_retried() -> None:
    pages = [PageInput(1, "SYNTHETIC BANK - TEST STATEMENT - NOT REAL\nNo transactions in this period")]
    llm = FakeLlm(empty_statement_reply())
    result = run(pages, STATEMENT, llm)
    assert result.calls == 1 and result.rows == []


def test_fallback_model_use_is_reported_for_review() -> None:
    llm = FakeLlm(invoice_reply())
    llm.model = "openai/gpt-oss-120b"
    llm.reply_model = "openai/gpt-oss-20b"
    result = run(invoice_pages(), INVOICE, llm)
    assert result.model == "openai/gpt-oss-20b"
    assert any("fallback model openai/gpt-oss-20b" in issue for issue in result.document_check_issues)


def test_main_model_use_is_not_reported() -> None:
    result = run(invoice_pages(), INVOICE, FakeLlm(invoice_reply()))
    assert result.model == "fake-model" and result.document_check_issues == []


def test_too_large_request_is_split_into_single_pages() -> None:
    too_large = LlmError("Groq rejected the request as too large for its per-minute limit", kind="too_large")
    llm = FakeLlm(too_large, statement_page1_reply(), statement_page2_reply())
    result = run(statement_pages(), STATEMENT, llm, pages_per_call=2)
    assert len(llm.requests) == 3                                   # the 2-page request, then each page alone
    assert "=== Page 1 ===" in llm.requests[1]["user"] and "=== Page 2 ===" not in llm.requests[1]["user"]
    assert len(result.rows) == 2


def test_a_refused_page_is_sent_in_two_halves_that_never_split_a_row() -> None:
    too_large = LlmError("Groq rejected the request as too large for its per-minute limit", kind="too_large")
    empty = json.loads(statement_page1_reply())
    empty["transactions"] = []
    llm = FakeLlm(too_large, json.dumps(empty), statement_page1_reply())    # header half, then the rows half
    result = run(statement_pages()[:1], STATEMENT, llm, pages_per_call=2)
    first, second = llm.requests[1]["user"], llm.requests[2]["user"]
    whole = statement_pages()[0].text
    # Each half is sent as the same page; together they hold every line of it, and the cut is before a row.
    assert "=== Page 1 ===" in first and "=== Page 1 ===" in second
    body = lambda u: u.split("=== Page 1 ===\n", 1)[1].split("\n\n=== End of text ===")[0]
    assert body(first) + "\n" + body(second) == whole
    assert body(second).splitlines()[0].startswith("02/04/2026")
    assert len(result.rows) == 1 and result.rows[0].fields["debit"].value == "5000.00"


def test_a_page_too_large_even_in_parts_explains_the_plan_limit() -> None:
    too_large = LlmError("Groq rejected the request as too large for its per-minute limit", kind="too_large")
    with pytest.raises(ExtractionError, match="Part of page 1 is still larger than the AI provider allows"):
        run(statement_pages()[:1], STATEMENT, FakeLlm(*[too_large] * 20), pages_per_call=2)


def test_a_reply_cut_off_by_the_provider_is_split_into_halves() -> None:
    cut = LlmError("Groq cut the reply off at the answer allowance", kind="cut_off")
    empty = json.loads(statement_page1_reply())
    empty["transactions"] = []
    llm = FakeLlm(cut, json.dumps(empty), statement_page1_reply())
    result = run(statement_pages()[:1], STATEMENT, llm, pages_per_call=2)
    assert len(llm.requests) == 3 and len(result.rows) == 1


def test_a_dash_in_a_cell_is_an_empty_field_not_an_invented_value() -> None:
    body = json.loads(statement_page1_reply())
    body["transactions"][0]["cheque_number"] = "-"
    result = run(statement_pages()[:1], STATEMENT, FakeLlm(json.dumps(body)), pages_per_call=1)
    cheque = result.rows[0].fields["cheque_number"]
    assert (cheque.raw, cheque.status) == (None, Status.MISSING) and "value_not_in_document" not in cheque.flags


def test_a_closing_balance_taken_from_a_transaction_row_is_not_used() -> None:
    body = json.loads(statement_page1_reply())
    row_line = "02/04/2026 NEFT SYNTHETIC VENDOR UTR123 5,000.00 5,000.00 Cr"
    body["statement"]["closing_balance"] = {"value": "5,000.00", "evidence": row_line, "page": 1, "confidence": 0.9}
    result = run(statement_pages()[:1], STATEMENT, FakeLlm(json.dumps(body)), pages_per_call=1)
    closing = result.header["closing_balance"]
    assert closing.raw is None and "Not printed on the statement" in " ".join(closing.messages)


def test_running_balances_offered_on_several_pages_are_not_a_conflict() -> None:
    # No closing balance label anywhere: each page's last running balance offered instead is not a reading of it.
    page1, page2 = json.loads(statement_page1_reply()), json.loads(statement_page2_reply())
    page1["statement"]["closing_balance"] = {"value": "5,000.00 Cr", "evidence": page1["transactions"][0]["row_text"],
                                             "page": 1, "confidence": 0.9}
    page2["statement"]["closing_balance"] = {"value": "7,500.00 Cr", "evidence": page2["transactions"][0]["row_text"],
                                             "page": 2, "confidence": 0.9}
    result = run(statement_pages(), STATEMENT, FakeLlm(json.dumps(page1), json.dumps(page2)), pages_per_call=1)
    closing = result.header["closing_balance"]
    assert closing.raw is None and "conflict" not in closing.flags and not closing.alternatives


def test_a_wrapped_narration_is_found_even_when_its_first_words_repeat() -> None:
    from tally_automation.extraction.service import _DocumentText
    text = "\n".join([
        "01/04/2026  Charges for SYNTHETIC Payment            5.00   1,000.00Dr",
        "            :000000000111",
        "02/04/2026  Charges for SYNTHETIC Payment            7.00   1,007.00Dr",
        "            :000000000222",
    ])
    doc = _DocumentText([PageInput(1, text)])
    assert doc.contains_wrapped("Charges for SYNTHETIC Payment :000000000222")   # the second row's
    assert doc.contains_wrapped("Charges for SYNTHETIC Payment :000000000111")
    assert not doc.contains_wrapped("Charges for SYNTHETIC Payment :000000000333")  # never printed
    assert not doc.contains_wrapped("Refund for SYNTHETIC Payment")


def test_a_part_that_still_fails_is_skipped_and_the_rest_of_the_page_is_kept() -> None:
    cut = LlmError("Groq cut the reply off at the answer allowance", kind="cut_off")
    empty = json.loads(statement_page1_reply())
    empty["transactions"] = []
    # The page is refused, then its first half reads fine and its second half keeps failing.
    llm = FakeLlm(cut, json.dumps(empty), *[cut] * 30)
    result = run(statement_pages()[:1], STATEMENT, llm, pages_per_call=2)
    assert any("Part of page 1 could not be read" in issue for issue in result.document_check_issues)


def run_kept(pages, llm, store, pages_per_call=1):
    return extract_document(pages, STATEMENT, llm, pages_per_call=pages_per_call, low_confidence=0.8, store=store)


def test_pages_read_before_a_failure_are_not_asked_again(tmp_path) -> None:
    store = ReplyStore(tmp_path / "kept")
    limit = LlmError("Groq daily limit reached", kind="transient")
    with pytest.raises(ExtractionError, match="daily limit"):
        run_kept(statement_pages(), FakeLlm(statement_page1_reply(), limit), store)
    assert store.count() == 1
    llm = FakeLlm(statement_page2_reply())
    result = run_kept(statement_pages(), llm, store)
    assert len(llm.requests) == 1 and "=== Page 2 ===" in llm.requests[0]["user"]
    assert result.calls == 1 and len(result.rows) == 2 and len(result.raw_responses) == 2
    store.clear()
    assert store.count() == 0


def test_a_page_read_in_halves_is_not_tried_whole_again(tmp_path) -> None:
    store = ReplyStore(tmp_path / "kept")
    cut = LlmError("Groq cut the reply off at the answer allowance", kind="cut_off")
    limit = LlmError("Groq daily limit reached", kind="transient")
    empty = json.loads(statement_page1_reply())
    empty["transactions"] = []
    pages = statement_pages()
    with pytest.raises(ExtractionError, match="daily limit"):
        run_kept(pages, FakeLlm(cut, json.dumps(empty), statement_page1_reply(), limit), store, pages_per_call=2)
    llm = FakeLlm(statement_page2_reply())
    result = run_kept(pages, llm, store, pages_per_call=2)      # neither the batch nor page 1 whole
    assert len(llm.requests) == 1 and "=== Page 1 ===" not in llm.requests[0]["user"]
    assert len(result.rows) == 2


def test_a_rejected_or_empty_reply_is_not_kept(tmp_path) -> None:
    store = ReplyStore(tmp_path / "kept")
    run_kept(statement_pages()[:1], FakeLlm(empty_statement_reply(), empty_statement_reply()), store)
    with pytest.raises(ExtractionError):
        run_kept(statement_pages()[1:], FakeLlm(*["{not json"] * 40), store)
    assert store.count() == 0


def test_an_unreadable_kept_reply_is_asked_again(tmp_path) -> None:
    store = ReplyStore(tmp_path / "kept")
    run_kept(statement_pages()[:1], FakeLlm(statement_page1_reply()), store)
    next(store.directory.glob("*.json")).write_text("broken", encoding="utf-8")
    assert run_kept(statement_pages()[:1], FakeLlm(statement_page1_reply()), store).calls == 1
