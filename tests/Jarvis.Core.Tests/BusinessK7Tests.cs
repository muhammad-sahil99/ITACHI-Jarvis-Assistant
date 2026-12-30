using System.Text.Json;
using Jarvis.Core.Bridge;
using Jarvis.Core.Business;

namespace Jarvis.Core.Tests;

/// <summary>K7: the app's Business view reads records, follow-ups and the summary through BusinessClient.</summary>
public class BusinessK7Tests
{
    [Fact]
    public void Business_client_parses_records_summary_and_follow_ups()
    {
        using var listDoc = JsonDocument.Parse("""
        {"ok":true,"kind":"invoices","count":2,"records":[
          {"id":"i2","number":"INV-2026-0002","customer":"Northwind","total_usd":250.5,"status":"sent","due_date":"2026-12-31","updated_at":1790000100},
          {"id":"i1","number":"INV-2026-0001","customer":"Contoso","total_usd":100,"status":"paid","due_date":"2026-12-01","paid_at":1790000000,"updated_at":1790000000}],
         "error":""}
        """);
        var list = BusinessClient.ParseList(listDoc.RootElement);
        Assert.True(list.Ok);
        Assert.Equal("invoices", list.Kind);
        Assert.Equal(2, list.Count);
        Assert.Equal(2, list.Records.Count);

        var first = list.Records[0];
        Assert.Equal("i2", first.Id);
        Assert.Equal("INV-2026-0002", first.RefText);
        Assert.Equal("Northwind", first.Title);
        Assert.Equal("sent", first.State);
        Assert.Equal(250.5, first.Amount, 4);
        Assert.Equal("250.50", first.AmountText);
        Assert.Equal("2026-12-31", first.DateText);
        Assert.Equal("INV-2026-0001", list.Records[1].RefText);

        // A lead has a name, a stage and a value instead of a customer and a total.
        using var leadDoc = JsonDocument.Parse("""
        {"ok":true,"kind":"leads","count":1,"records":[
          {"id":"l1","name":"Ada Lovelace","contact":"ada@example.com","source":"referral","stage":"qualified","value_usd":1200,"next_follow_up":"2026-12-30","notes":"wants a quote"}],
         "error":""}
        """);
        var lead = BusinessClient.ParseList(leadDoc.RootElement).Records[0];
        Assert.Equal("l1", lead.Id);
        Assert.Equal("Ada Lovelace", lead.Title);
        Assert.Equal("qualified", lead.State);
        Assert.Equal(1200, lead.Amount, 4);
        Assert.Equal("1200.00", lead.AmountText);
        Assert.Equal("2026-12-30", lead.DateText);
        Assert.Equal("ada@example.com", lead.Detail);
        Assert.Equal("—", lead.RefText);
        Assert.Equal("—", new BusinessRecord().DateText);

        using var summaryDoc = JsonDocument.Parse("""
        {"ok":true,"open_leads":3,"follow_ups_due":1,
         "follow_ups":[{"id":"l1","name":"Ada Lovelace","next_follow_up":"2026-12-30"}],
         "unpaid_invoices":2,"unpaid_total_usd":350.5,"open_orders":1,"quotes":4}
        """);
        var summary = BusinessClient.ParseSummary(summaryDoc.RootElement);
        Assert.Equal(3, summary.OpenLeads);
        Assert.Equal(1, summary.FollowUpsDue);
        Assert.Equal(2, summary.UnpaidInvoices);
        Assert.Equal(350.5, summary.UnpaidTotalUsd, 4);
        Assert.Equal(1, summary.OpenOrders);
        Assert.Equal(4, summary.Quotes);
        Assert.Equal("Ada Lovelace", summary.FollowUps[0].Name);
        // The line shown at the top of the Business view carries every count and the unpaid total.
        Assert.Contains("Open leads 3", summary.Line);
        Assert.Contains("follow-ups due 1", summary.Line);
        Assert.Contains("unpaid invoices 2 ($350.50)", summary.Line);
        Assert.Contains("open orders 1", summary.Line);
        Assert.Contains("quotes 4", summary.Line);

        using var followDoc = JsonDocument.Parse("""
        {"ok":true,"on":"2026-12-30","count":1,"follow_ups":[{"id":"l1","name":"Ada Lovelace","next_follow_up":"2026-12-30"}]}
        """);
        var follow = BusinessClient.ParseFollowUps(followDoc.RootElement);
        Assert.Equal("2026-12-30", follow.On);
        Assert.Equal(1, follow.Count);
        Assert.Equal("l1", follow.FollowUps[0].Id);
        Assert.Equal("2026-12-30", follow.FollowUps[0].NextFollowUp);

        // Non-object replies are rejected so the view can show an error instead of empty rows.
        using var bad = JsonDocument.Parse("[]");
        Assert.Throws<BridgeException>(() => BusinessClient.ParseList(bad.RootElement));
        Assert.Throws<BridgeException>(() => BusinessClient.ParseSummary(bad.RootElement));
        Assert.Throws<BridgeException>(() => BusinessClient.ParseFollowUps(bad.RootElement));
    }

    [Fact]
    public void Business_editor_validates_fields_search_and_action_labels()
    {
        var today = new DateTime(2026, 12, 30);
        var editor = new BusinessEditor();

        // NEW lead: defaults, empty name and bad value are refused before any save.
        editor.StartNew("leads", today);
        Assert.Equal("leads", editor.Kind);
        Assert.Null(editor.Editing);
        Assert.Equal("NEW LEAD", editor.Title);
        Assert.Equal("new", editor.Status);
        Assert.Equal("", editor.Date);
        Assert.Equal("", editor.ActionLabel);
        Assert.False(editor.TryBuildPayload(out _, out _, out string error));
        Assert.Equal("Lead name is required.", error);
        editor.Name = "Ada Lovelace";
        editor.ValueText = "-5";
        Assert.False(editor.TryBuildPayload(out _, out _, out error));
        Assert.Contains("Value", error);
        editor.ValueText = "1 200,50"; // space is not a number; a decimal comma is accepted
        Assert.False(editor.TryBuildPayload(out _, out _, out error));
        editor.ValueText = "1200,50";
        editor.Status = "qualified";
        editor.Extra = "ada@example.com";
        editor.Source = "referral";
        editor.Date = "2027-01-02";
        editor.Lines = "wants a quote";
        Assert.True(editor.TryBuildPayload(out string kind, out var leadPayload, out error));
        Assert.Equal("leads", kind);
        Assert.Equal(1200.5, leadPayload["value_usd"]);
        Assert.Equal("qualified", leadPayload["stage"]);
        Assert.Equal("wants a quote", leadPayload["notes"]);
        Assert.False(leadPayload.ContainsKey("id"));

        // NEW quote: due date defaults to 14 days from today; customer and item lines are checked.
        editor.StartNew("quotes", today);
        Assert.Equal("NEW QUOTE", editor.Title);
        Assert.Equal("draft", editor.Status);
        Assert.Equal("2027-01-13", editor.Date);
        Assert.False(editor.TryBuildPayload(out _, out _, out error));
        Assert.Equal("Customer is required.", error);
        editor.Name = "Northwind";
        Assert.False(editor.TryBuildPayload(out _, out _, out error));
        Assert.Contains("at least one item line", error);
        editor.Lines = "Audit | 2 | 125.25";
        Assert.True(editor.TryBuildPayload(out kind, out var quotePayload, out error));
        Assert.Equal("quotes", kind);
        Assert.Equal("2027-01-13", quotePayload["valid_until"]);
        var itemRows = Assert.IsType<List<Dictionary<string, object?>>>(quotePayload["items"]);
        Assert.Equal("Audit", itemRows[0]["description"]);

        // Orders have no date field and send tracking, not notes.
        editor.StartNew("orders", today);
        Assert.Equal("", editor.Date);
        editor.Name = "Northwind";
        editor.Extra = "TRK-9";
        editor.Lines = "Audit | 2 | 125.25";
        Assert.True(editor.TryBuildPayload(out kind, out var orderPayload, out error));
        Assert.Equal("orders", kind);
        Assert.Equal("TRK-9", orderPayload["tracking"]);
        Assert.Equal("", orderPayload["notes"]);
        Assert.False(orderPayload.ContainsKey("due_date"));

        // Edit mode: fields come from the record, the title shows its number and the id is kept.
        var invoice = new BusinessRecord
        {
            Id = "i1", Number = "INV-2026-0001", Customer = "Northwind", Status = "sent", DueDate = "2027-01-13", QuoteId = "q1",
            Notes = "From quote Q-2026-0001", Items = new() { new BusinessItem { Description = "Audit", Qty = 2, UnitPriceUsd = 125.25, LineTotalUsd = 250.5 } },
        };
        editor.Load("invoices", invoice);
        Assert.Equal("EDIT INVOICE · INV-2026-0001", editor.Title);
        Assert.Equal("Northwind", editor.Name);
        Assert.Equal("sent", editor.Status);
        Assert.Equal("2027-01-13", editor.Date);
        Assert.Equal("Audit | 2 | 125.25", editor.Lines);
        Assert.Equal("From quote Q-2026-0001", editor.Extra);
        Assert.Equal("MARK PAID", editor.ActionLabel);
        Assert.True(editor.TryBuildPayload(out kind, out var editPayload, out error));
        Assert.Equal("i1", editPayload["id"]);
        Assert.Equal("q1", editPayload["quote_id"]);

        // A paid invoice, a won lead, a lost lead and a delivered order have no next step.
        editor.Load("invoices", new BusinessRecord { Id = "i2", Customer = "Northwind", Status = "paid", DueDate = "2027-01-13", Items = invoice.Items });
        Assert.Equal("", editor.ActionLabel);
        Assert.False(editor.TryBuildAction(today, out _, out _, out _, out _, out error));
        Assert.Equal("This invoice is already paid.", error);
        editor.Load("leads", new BusinessRecord { Id = "l1", Name = "Ada", Stage = "won" });
        Assert.Equal("", editor.ActionLabel);
        Assert.False(editor.TryBuildAction(today, out _, out _, out _, out _, out error));
        Assert.Contains("won or lost", error);
        editor.Load("leads", new BusinessRecord { Id = "l2", Name = "Ada", Stage = "lost" });
        Assert.Equal("", editor.ActionLabel);
        editor.Load("orders", new BusinessRecord { Id = "o1", Customer = "Northwind", Status = "delivered" });
        Assert.Equal("", editor.ActionLabel);
        // A quote with no items cannot become an invoice yet.
        editor.Load("quotes", new BusinessRecord { Id = "q1", Number = "Q-2026-0001", Customer = "Northwind", Status = "accepted" });
        Assert.Equal("", editor.ActionLabel);
        Assert.False(editor.TryBuildAction(today, out _, out _, out _, out _, out error));
        Assert.Contains("item line", error);

        // Search keeps rows whose cells contain the text, in any letter case.
        var records = new[]
        {
            new BusinessRecord { Id = "a", Number = "INV-2026-0001", Customer = "Northwind", Status = "sent", TotalUsd = 250.5, DueDate = "2027-01-13" },
            new BusinessRecord { Id = "b", Number = "INV-2026-0002", Customer = "Contoso", Status = "paid", TotalUsd = 100, DueDate = "2026-12-01" },
        };
        Assert.Equal(2, BusinessEditor.Rows(records, false, "", "").Count);
        var byCustomer = Assert.Single(BusinessEditor.Rows(records, false, "  northWIND ", ""));
        Assert.Equal("a", byCustomer.Id);
        Assert.Equal("250.50", byCustomer.Cells[3]);
        Assert.Equal("2027-01-13", byCustomer.Cells[4]);
        var byStatus = Assert.Single(BusinessEditor.Rows(records, false, "paid", ""));
        Assert.Equal("b", byStatus.Id);
        Assert.Empty(BusinessEditor.Rows(records, false, "no such record", ""));

        // Follow-up rows show the due date and the day the list is for.
        var due = new[] { new BusinessRecord { Id = "l1", Name = "Ada Lovelace", Stage = "follow-up", NextFollowUp = "2026-12-30" } };
        var dueRow = Assert.Single(BusinessEditor.Rows(due, true, "ada", "2026-12-30"));
        Assert.Equal(new[] { "—", "Ada Lovelace", "follow-up", "—", "2026-12-30", "due 2026-12-30" }, dueRow.Cells);
        Assert.Single(BusinessEditor.Rows(due, true, "due 2026", "2026-12-30"));
        Assert.Empty(BusinessEditor.Rows(due, true, "bob", "2026-12-30"));
    }

    [Fact]
    public void Business_actions_build_save_payloads_and_parse_item_lines()
    {
        // Item lines for the editor: one item per line, description | qty | price.
        string text = BusinessActions.ItemsText(new[]
        {
            new BusinessItem { Description = "Audit", Qty = 2, UnitPriceUsd = 125.25 },
            new BusinessItem { Description = "On-site visit", Qty = 1.5, UnitPriceUsd = 80 },
        });
        Assert.Equal("Audit | 2 | 125.25\r\nOn-site visit | 1.5 | 80.00", text);
        Assert.True(BusinessActions.TryParseItems(text, out var parsed, out string error));
        Assert.Equal("", error);
        Assert.Equal(2, parsed.Count);
        Assert.Equal("Audit", parsed[0].Description);
        Assert.Equal(2, parsed[0].Qty, 4);
        Assert.Equal(125.25, parsed[0].UnitPriceUsd, 4);
        Assert.Equal(250.5, parsed[0].LineTotalUsd, 4);
        Assert.Equal(120, parsed[1].LineTotalUsd, 4);

        // Bad lines never reach the store: the screen shows the message instead.
        Assert.False(BusinessActions.TryParseItems("", out _, out error));
        Assert.Contains("at least one item line", error);
        Assert.False(BusinessActions.TryParseItems("Audit only", out _, out error));
        Assert.Contains("description | quantity | price", error);
        Assert.False(BusinessActions.TryParseItems("Audit | zero | 10", out _, out error));
        Assert.Contains("Quantity", error);
        Assert.False(BusinessActions.TryParseItems("Audit | 2 | -5", out _, out error));
        Assert.Contains("Price", error);
        Assert.False(BusinessActions.TryParseItems(" | 2 | 5", out _, out error));
        Assert.Contains("description", error);

        // Quick steps follow the fixed status lists.
        Assert.Equal("contacted", BusinessActions.NextLeadStage("new"));
        Assert.Equal("qualified", BusinessActions.NextLeadStage("contacted"));
        Assert.Equal("won", BusinessActions.NextLeadStage("qualified"));
        Assert.Null(BusinessActions.NextLeadStage("won"));
        Assert.Null(BusinessActions.NextLeadStage("lost"));
        Assert.Equal("paid", BusinessActions.NextOrderStatus("placed"));
        Assert.Equal("shipped", BusinessActions.NextOrderStatus("paid"));
        Assert.Equal("delivered", BusinessActions.NextOrderStatus("shipped"));
        Assert.Null(BusinessActions.NextOrderStatus("delivered"));
        Assert.Null(BusinessActions.NextOrderStatus("cancelled"));
        Assert.Equal("2027-01-13", BusinessActions.DefaultDueDate(new DateTime(2026, 12, 30)));

        // A new lead has no id; an edit keeps the id and every field the screen does not show.
        var newLead = BusinessActions.LeadPayload(null, "Ada Lovelace", "ada@example.com", "referral", "new", 1200, "2027-01-02", "wants a quote");
        Assert.False(newLead.ContainsKey("id"));
        Assert.Equal("referral", newLead["source"]);
        var existingLead = new BusinessRecord { Id = "l1", Name = "Ada Lovelace", Contact = "ada@example.com", Source = "referral", Stage = "qualified", ValueUsd = 1200, NextFollowUp = "2027-01-02", Notes = "wants a quote" };
        var advanced = BusinessActions.AdvanceLead(existingLead, BusinessActions.NextLeadStage(existingLead.Stage)!);
        Assert.Equal("l1", advanced["id"]);
        Assert.Equal("won", advanced["stage"]);
        Assert.Equal("referral", advanced["source"]);
        Assert.Equal("ada@example.com", advanced["contact"]);
        Assert.Equal(1200.0, advanced["value_usd"]);
        Assert.Equal("wants a quote", advanced["notes"]);

        // A quote becomes an invoice with the same customer and items, a draft status and a quote link.
        var quote = new BusinessRecord
        {
            Id = "q1", Number = "Q-2026-0001", Customer = "Northwind", Status = "accepted", ValidUntil = "2027-01-05",
            Items = new() { new BusinessItem { Description = "Audit", Qty = 2, UnitPriceUsd = 125.25, LineTotalUsd = 250.5 } },
        };
        var invoice = BusinessActions.InvoiceFromQuote(quote, "2027-01-13");
        Assert.Equal("Northwind", invoice["customer"]);
        Assert.Equal("draft", invoice["status"]);
        Assert.Equal("2027-01-13", invoice["due_date"]);
        Assert.Equal("q1", invoice["quote_id"]);
        Assert.Equal("From quote Q-2026-0001", invoice["notes"]);
        Assert.False(invoice.ContainsKey("id"));
        var invoiceItems = Assert.IsType<List<Dictionary<string, object?>>>(invoice["items"]);
        Assert.Equal("Audit", invoiceItems[0]["description"]);
        Assert.Equal(2.0, invoiceItems[0]["qty"]);
        Assert.Equal(125.25, invoiceItems[0]["unit_price_usd"]);

        // Marking paid changes only the status and keeps the id, date, quote link and items.
        var savedInvoice = new BusinessRecord { Id = "i1", Number = "INV-2026-0001", Customer = "Northwind", Status = "sent", DueDate = "2027-01-13", QuoteId = "q1", Notes = "From quote Q-2026-0001", Items = quote.Items };
        var paid = BusinessActions.InvoicePaid(savedInvoice);
        Assert.Equal("i1", paid["id"]);
        Assert.Equal("paid", paid["status"]);
        Assert.Equal("2027-01-13", paid["due_date"]);
        Assert.Equal("q1", paid["quote_id"]);
        Assert.Equal("Northwind", paid["customer"]);

        // An order step keeps the tracking and invoice link; orders send no free notes.
        var order = new BusinessRecord { Id = "o1", Customer = "Northwind", Status = "placed", Tracking = "TRK-9", InvoiceId = "i1", Items = quote.Items };
        var shipped = BusinessActions.AdvanceOrder(order, "shipped");
        Assert.Equal("o1", shipped["id"]);
        Assert.Equal("shipped", shipped["status"]);
        Assert.Equal("TRK-9", shipped["tracking"]);
        Assert.Equal("i1", shipped["invoice_id"]);

        // A save reply without a record is an error, not an empty record.
        using var noRecord = JsonDocument.Parse("{\"ok\":true}");
        Assert.Throws<BridgeException>(() => BusinessClient.ParseSaved(noRecord.RootElement));
    }

    [Fact]
    public async Task Real_sidecar_business_records_read_back_through_the_client()
    {
        string home = TestWorkspace.TempDir("k7-business");
        var options = new BridgeOptions
        {
            FileName = "python3",
            Arguments = "-m jarvis_ai.sidecar",
            WorkingDirectory = TestWorkspace.RepoRoot,
            Environment = new Dictionary<string, string?>
            {
                ["PYTHONPATH"] = Path.Combine(TestWorkspace.RepoRoot, "python"),
                ["JARVIS_HOME"] = home,
                ["PYTHONDONTWRITEBYTECODE"] = "1",
                ["PYTHONUNBUFFERED"] = "1",
            },
        };
        await using var bridge = BridgeClient.Start(options);
        await bridge.InitializeAsync();
        var client = new BusinessClient(bridge);

        // Empty home: the screen shows zero counts and no rows, not an error.
        var empty = await client.SummaryAsync();
        Assert.Equal(0, empty.OpenLeads);
        Assert.Equal(0, empty.FollowUpsDue);
        Assert.Equal(0, (await client.ListAsync("leads")).Count);

        // Save one lead with a follow-up date in the past so it is due now.
        await bridge.CallAsync("business.save", new Dictionary<string, object?>
        {
            ["kind"] = "leads",
            ["record"] = new Dictionary<string, object?>
            {
                ["name"] = "Ada Lovelace", ["contact"] = "ada@example.com", ["source"] = "referral",
                ["stage"] = "qualified", ["value_usd"] = 1200, ["next_follow_up"] = "2020-01-01",
            },
        }, TimeSpan.FromSeconds(20));

        var leads = await client.ListAsync("leads");
        Assert.Equal(1, leads.Count);
        Assert.Equal("leads", leads.Kind);
        var lead = Assert.Single(leads.Records);
        Assert.Equal("Ada Lovelace", lead.Title);
        Assert.Equal("qualified", lead.State);
        Assert.Equal(1200, lead.Amount, 4);
        Assert.Equal("2020-01-01", lead.DateText);
        Assert.Equal("ada@example.com", lead.Detail);
        Assert.NotEmpty(lead.Id);

        // Save a sent invoice and an order; totals come from the line items.
        var invoiceSaved = await bridge.CallAsync("business.save", new Dictionary<string, object?>
        {
            ["kind"] = "invoices",
            ["record"] = new Dictionary<string, object?>
            {
                ["customer"] = "Northwind", ["status"] = "sent", ["due_date"] = "2026-12-31",
                ["items"] = new[] { new Dictionary<string, object?> { ["description"] = "Audit", ["qty"] = 2, ["unit_price_usd"] = 125.25 } },
            },
        }, TimeSpan.FromSeconds(20));
        string invoiceId = invoiceSaved.GetProperty("record").GetProperty("id").GetString()!;
        Assert.StartsWith("INV-", invoiceSaved.GetProperty("record").GetProperty("number").GetString());

        var invoices = await client.ListAsync("invoices");
        Assert.Equal(1, invoices.Count);
        var invoice = Assert.Single(invoices.Records);
        Assert.Equal(invoiceId, invoice.Id);
        Assert.Equal("Northwind", invoice.Title);
        Assert.Equal("sent", invoice.State);
        Assert.Equal(250.5, invoice.Amount, 4);
        Assert.Equal("250.50", invoice.AmountText);
        Assert.Equal("2026-12-31", invoice.DateText);

        // Summary and follow-ups read the same saved data.
        var summary = await client.SummaryAsync();
        Assert.Equal(1, summary.OpenLeads);
        Assert.Equal(1, summary.FollowUpsDue);
        Assert.Equal(1, summary.UnpaidInvoices);
        Assert.Equal(250.5, summary.UnpaidTotalUsd, 4);
        Assert.Equal("Ada Lovelace", summary.FollowUps[0].Name);
        Assert.Contains("Open leads 1", summary.Line);

        var followUps = await client.FollowUpsAsync();
        Assert.Equal(1, followUps.Count);
        Assert.Equal("Ada Lovelace", followUps.FollowUps[0].Name);
        Assert.Equal("2020-01-01", followUps.FollowUps[0].NextFollowUp);

        // Delete removes the lead and the list is empty again.
        await client.DeleteAsync("leads", lead.Id);
        Assert.Equal(0, (await client.ListAsync("leads")).Count);
        Assert.Equal(0, (await client.SummaryAsync()).OpenLeads);

        // An unknown id fails cleanly through the bridge.
        var error = await Assert.ThrowsAsync<BridgeException>(() => client.DeleteAsync("leads", lead.Id));
        Assert.False(string.IsNullOrWhiteSpace(error.Message));

        // The records live in business.json on this machine.
        Assert.True(File.Exists(Path.Combine(home, "business.json")));
        Assert.Contains("\"customer\": \"Northwind\"", File.ReadAllText(Path.Combine(home, "business.json")));
    }

    [Fact]
    public async Task Real_sidecar_editor_payloads_save_advance_and_convert_records()
    {
        string home = TestWorkspace.TempDir("k7-editor");
        var options = new BridgeOptions
        {
            FileName = "python3",
            Arguments = "-m jarvis_ai.sidecar",
            WorkingDirectory = TestWorkspace.RepoRoot,
            Environment = new Dictionary<string, string?>
            {
                ["PYTHONPATH"] = Path.Combine(TestWorkspace.RepoRoot, "python"),
                ["JARVIS_HOME"] = home,
                ["PYTHONDONTWRITEBYTECODE"] = "1",
                ["PYTHONUNBUFFERED"] = "1",
            },
        };
        await using var bridge = BridgeClient.Start(options);
        await bridge.InitializeAsync();
        var client = new BusinessClient(bridge);

        // NEW lead from the editor's fields, saved through the same client the screen uses.
        var leadPayload = BusinessActions.LeadPayload(null, "Ada Lovelace", "ada@example.com", "referral", "new", 1200, "2020-01-01", "wants a quote");
        var lead = await client.SaveAsync("leads", leadPayload);
        Assert.NotEmpty(lead.Id);
        Assert.Equal("Ada Lovelace", lead.Name);
        Assert.Equal("referral", lead.Source);
        Assert.Equal("new", lead.State);
        Assert.Equal(1200, lead.ValueUsd, 4);
        Assert.Equal("wants a quote", lead.Notes);

        // ADVANCE STAGE keeps source, contact, value and notes.
        var moved = await client.SaveAsync("leads", BusinessActions.AdvanceLead(lead, BusinessActions.NextLeadStage(lead.State)!));
        Assert.Equal(lead.Id, moved.Id);
        Assert.Equal("contacted", moved.State);
        Assert.Equal("referral", moved.Source);
        Assert.Equal("ada@example.com", moved.Contact);
        Assert.Equal("wants a quote", moved.Notes);

        // A new quote typed in the editor: item lines are parsed before save.
        Assert.True(BusinessActions.TryParseItems("Audit | 2 | 125.25\r\nOn-site visit | 1 | 80", out var items, out _));
        var quotePayload = BusinessActions.DocumentPayload("quotes", null, "Northwind", "sent", "2027-01-05", "", "annual check", items);
        var quote = await client.SaveAsync("quotes", quotePayload);
        Assert.StartsWith("Q-", quote.Number);
        Assert.Equal("sent", quote.State);
        Assert.Equal(2, quote.Items.Count);
        Assert.Equal(330.5, quote.TotalUsd, 4);
        Assert.Equal("annual check", quote.Notes);
        Assert.Equal("2027-01-05", quote.ValidUntil);

        // Editing the quote keeps its id and number and changes the status.
        var accepted = await client.SaveAsync("quotes", BusinessActions.DocumentPayload("quotes", quote, "Northwind", "accepted", "2027-01-05", "", "annual check", quote.Items));
        Assert.Equal(quote.Id, accepted.Id);
        Assert.Equal(quote.Number, accepted.Number);
        Assert.Equal("accepted", accepted.State);

        // MAKE INVOICE: the quote becomes a draft invoice linked to the quote.
        var invoice = await client.SaveAsync("invoices", BusinessActions.InvoiceFromQuote(accepted, BusinessActions.DefaultDueDate(new DateTime(2026, 12, 30))));
        Assert.StartsWith("INV-", invoice.Number);
        Assert.Equal("draft", invoice.State);
        Assert.Equal("Northwind", invoice.Customer);
        Assert.Equal(accepted.Id, invoice.QuoteId);
        Assert.Equal("2027-01-13", invoice.DueDate);
        Assert.Equal(2, invoice.Items.Count);
        Assert.Equal(330.5, invoice.TotalUsd, 4);
        Assert.Contains("Q-", invoice.Notes);

        // The lists now show the same converted records.
        Assert.Equal(1, (await client.ListAsync("invoices")).Count);
        var invoiceRow = (await client.ListAsync("invoices")).Records.Single(r => r.Id == invoice.Id);
        Assert.Equal(invoice.QuoteId, invoiceRow.QuoteId);
        Assert.Equal(2, invoiceRow.Items.Count);
        Assert.Equal("annual check", (await client.ListAsync("quotes")).Records.Single(r => r.Id == quote.Id).Notes);

        // MARK PAID: status becomes paid, paid_at is set and the due date and items stay.
        Assert.Equal(0, (await client.SummaryAsync()).UnpaidInvoices);
        var sent = await client.SaveAsync("invoices", BusinessActions.DocumentPayload("invoices", invoice, invoice.Customer, "sent", invoice.DueDate, "", invoice.Notes, invoice.Items));
        Assert.Equal("sent", sent.State);
        Assert.Equal(1, (await client.SummaryAsync()).UnpaidInvoices);
        Assert.Equal(330.5, (await client.SummaryAsync()).UnpaidTotalUsd, 4);
        var paid = await client.SaveAsync("invoices", BusinessActions.InvoicePaid(sent));
        Assert.Equal(sent.Id, paid.Id);
        Assert.Equal(sent.Number, paid.Number);
        Assert.Equal("paid", paid.State);
        Assert.True(paid.PaidAt > 0);
        Assert.Equal(invoice.QuoteId, paid.QuoteId);
        Assert.Equal(330.5, paid.TotalUsd, 4);
        Assert.Equal(0, (await client.SummaryAsync()).UnpaidInvoices);

        // An order from the editor: ADVANCE ORDER moves placed to paid and keeps tracking.
        var orderPayload = BusinessActions.DocumentPayload("orders", null, "Northwind", "placed", "", "TRK-9", "", items);
        var order = await client.SaveAsync("orders", orderPayload);
        Assert.StartsWith("ORD-", order.Number);
        Assert.Equal("placed", order.State);
        Assert.Equal("TRK-9", order.Tracking);
        var nextOrder = await client.SaveAsync("orders", BusinessActions.AdvanceOrder(order, BusinessActions.NextOrderStatus(order.State)!));
        Assert.Equal(order.Id, nextOrder.Id);
        Assert.Equal("paid", nextOrder.State);
        Assert.Equal("TRK-9", nextOrder.Tracking);

        // A lead with no name fails with a clear sidecar message; nothing was saved.
        var bad = await Assert.ThrowsAsync<BridgeException>(() => client.SaveAsync("leads", BusinessActions.LeadPayload(null, "  ", "", "", "new", 0, "", "")));
        Assert.Contains("name", bad.Message, StringComparison.OrdinalIgnoreCase);
        Assert.Equal(1, (await client.ListAsync("leads")).Count);
    }

    [Fact]
    public async Task Business_screen_editor_and_quick_steps_run_against_the_real_sidecar()
    {
        string home = TestWorkspace.TempDir("k7-screen");
        var options = new BridgeOptions
        {
            FileName = "python3",
            Arguments = "-m jarvis_ai.sidecar",
            WorkingDirectory = TestWorkspace.RepoRoot,
            Environment = new Dictionary<string, string?>
            {
                ["PYTHONPATH"] = Path.Combine(TestWorkspace.RepoRoot, "python"),
                ["JARVIS_HOME"] = home,
                ["PYTHONDONTWRITEBYTECODE"] = "1",
                ["PYTHONUNBUFFERED"] = "1",
            },
        };
        await using var bridge = BridgeClient.Start(options);
        await bridge.InitializeAsync();
        var client = new BusinessClient(bridge);
        var editor = new BusinessEditor();
        var today = new DateTime(2026, 12, 30);

        // The view's editor: NEW → fill fields → TryBuildPayload → business.save, the same calls SAVE makes.
        editor.StartNew("leads", today);
        editor.Name = "Ada Lovelace";
        editor.Extra = "ada@example.com";
        editor.Source = "referral";
        editor.Status = "new";
        editor.ValueText = "1200.50";
        editor.Date = "2020-01-01";
        editor.Lines = "wants an audit quote";
        Assert.True(editor.TryBuildPayload(out string kind, out var payload, out string error), error);
        var lead = await client.SaveAsync(kind, payload);
        Assert.Equal("Ada Lovelace", lead.Title);
        Assert.Equal(1200.5, lead.ValueUsd, 4);

        // The row is selected again after the save; the editor loads it and offers ADVANCE STAGE.
        var leads = await client.ListAsync("leads");
        var leadRow = Assert.Single(BusinessEditor.Rows(leads.Records, false, "ada", ""));
        Assert.Equal(lead.Id, leadRow.Id);
        editor.Load("leads", leads.Records.Single(r => r.Id == leadRow.Id));
        Assert.Equal("ADVANCE STAGE", editor.ActionLabel);
        Assert.True(editor.TryBuildAction(today, out kind, out payload, out string switchTo, out string note, out error), error);
        Assert.Equal("leads", kind);
        Assert.Equal("", switchTo);
        Assert.Equal("Lead moved to contacted.", note);
        var moved = await client.SaveAsync(kind, payload);
        Assert.Equal(lead.Id, moved.Id);
        Assert.Equal("contacted", moved.State);
        Assert.Equal("referral", moved.Source);
        Assert.Equal("wants an audit quote", moved.Notes);
        editor.Load("leads", moved);
        Assert.Equal("ADVANCE STAGE", editor.ActionLabel);

        // NEW quote with item lines → save → MAKE INVOICE switches the list to invoices.
        editor.StartNew("quotes", today);
        editor.Name = "Northwind";
        editor.Status = "sent";
        editor.Date = "2027-01-05";
        editor.Extra = "annual check";
        editor.Lines = "Audit | 2 | 125.25\r\nOn-site visit | 1 | 80";
        Assert.True(editor.TryBuildPayload(out kind, out payload, out error), error);
        Assert.Equal("quotes", kind);
        var quote = await client.SaveAsync(kind, payload);
        Assert.StartsWith("Q-", quote.Number);
        Assert.Equal(330.5, quote.TotalUsd, 4);
        editor.Load("quotes", quote);
        Assert.Equal("MAKE INVOICE", editor.ActionLabel);
        Assert.Equal("Audit | 2 | 125.25\r\nOn-site visit | 1 | 80.00", editor.Lines);
        Assert.True(editor.TryBuildAction(today, out kind, out payload, out switchTo, out note, out error), error);
        Assert.Equal("invoices", kind);
        Assert.Equal("invoices", switchTo);
        Assert.Contains("Invoice created from quote Q-", note);
        Assert.Contains("Due 2027-01-13", note);
        var invoice = await client.SaveAsync(kind, payload);
        Assert.StartsWith("INV-", invoice.Number);
        Assert.Equal("draft", invoice.State);
        Assert.Equal(quote.Id, invoice.QuoteId);
        Assert.Equal("2027-01-13", invoice.DueDate);
        Assert.Equal(330.5, invoice.TotalUsd, 4);

        // The invoice list shows the new row (search for its number), then MARK PAID.
        var invoices = await client.ListAsync("invoices");
        var invoiceRow = Assert.Single(BusinessEditor.Rows(invoices.Records, false, invoice.Number, ""));
        Assert.Equal(invoice.Id, invoiceRow.Id);
        Assert.Equal("330.50", invoiceRow.Cells[3]);
        editor.Load("invoices", invoices.Records.Single(r => r.Id == invoiceRow.Id));
        Assert.Equal("MARK PAID", editor.ActionLabel);
        Assert.True(editor.TryBuildAction(today, out kind, out payload, out switchTo, out note, out error), error);
        Assert.Equal("invoices", kind);
        Assert.Equal("Invoice marked paid. No payment was taken here.", note);
        var paid = await client.SaveAsync(kind, payload);
        Assert.Equal(invoice.Id, paid.Id);
        Assert.Equal("paid", paid.State);
        Assert.True(paid.PaidAt > 0);
        Assert.Equal(quote.Id, paid.QuoteId);
        Assert.Equal(330.5, paid.TotalUsd, 4);
        editor.Load("invoices", paid);
        Assert.Equal("", editor.ActionLabel);
        Assert.False(editor.TryBuildAction(today, out _, out _, out _, out _, out error));
        Assert.Equal(0, (await client.SummaryAsync()).UnpaidInvoices);

        // NEW order → ADVANCE ORDER; the tracking stays and the step note names the move.
        editor.StartNew("orders", today);
        editor.Name = "Northwind";
        editor.Status = "placed";
        editor.Extra = "TRK-9";
        editor.Lines = "Audit | 2 | 125.25";
        Assert.True(editor.TryBuildPayload(out kind, out payload, out error), error);
        var order = await client.SaveAsync(kind, payload);
        Assert.StartsWith("ORD-", order.Number);
        Assert.Equal("TRK-9", order.Tracking);
        editor.Load("orders", order);
        Assert.Equal("ADVANCE ORDER", editor.ActionLabel);
        Assert.True(editor.TryBuildAction(today, out kind, out payload, out switchTo, out note, out error), error);
        Assert.Equal("Order moved to paid.", note);
        var nextOrder = await client.SaveAsync(kind, payload);
        Assert.Equal(order.Id, nextOrder.Id);
        Assert.Equal("paid", nextOrder.State);
        Assert.Equal("TRK-9", nextOrder.Tracking);

        // A changed record from the editor keeps its id and number and shows the new value in the grid.
        editor.Load("leads", moved);
        editor.Status = "qualified";
        editor.ValueText = "1500";
        Assert.True(editor.TryBuildPayload(out kind, out payload, out error), error);
        var qualified = await client.SaveAsync(kind, payload);
        Assert.Equal(lead.Id, qualified.Id);
        Assert.Equal("qualified", qualified.State);
        Assert.Equal(1500, qualified.ValueUsd, 4);
        var qualifiedRow = Assert.Single(BusinessEditor.Rows((await client.ListAsync("leads")).Records, false, "qualified", ""));
        Assert.Equal("qualified", qualifiedRow.Cells[2]);
        Assert.Equal("1500.00", qualifiedRow.Cells[3]);

        // A lead with no name never reaches the sidecar from the editor.
        editor.StartNew("leads", today);
        Assert.False(editor.TryBuildPayload(out _, out _, out error));
        Assert.Equal("Lead name is required.", error);
        Assert.Equal(1, (await client.ListAsync("leads")).Count);

        // Everything above is in the one local file the screen reads.
        Assert.True(File.Exists(Path.Combine(home, "business.json")));
        Assert.Contains("TRK-9", File.ReadAllText(Path.Combine(home, "business.json")));
    }
}
