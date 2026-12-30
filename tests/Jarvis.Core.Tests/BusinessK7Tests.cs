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
}
