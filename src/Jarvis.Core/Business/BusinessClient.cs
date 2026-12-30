using System.Globalization;
using System.Text.Json;
using System.Text.Json.Serialization;
using Jarvis.Core.Bridge;

namespace Jarvis.Core.Business;

/// <summary>K7: one line item on a quote, invoice or order.</summary>
public sealed class BusinessItem
{
    public string Description { get; set; } = "";
    public double Qty { get; set; } = 1;
    [JsonPropertyName("unit_price_usd")] public double UnitPriceUsd { get; set; }
    [JsonPropertyName("line_total_usd")] public double LineTotalUsd { get; set; }
}

/// <summary>K7: one lead, quote, invoice or order from business.json. Missing fields stay empty.</summary>
public sealed class BusinessRecord
{
    public string Id { get; set; } = "";
    public string Number { get; set; } = "";
    public string Name { get; set; } = "";
    public string Customer { get; set; } = "";
    public string Contact { get; set; } = "";
    public string Source { get; set; } = "";
    public string Stage { get; set; } = "";
    public string Status { get; set; } = "";
    [JsonPropertyName("value_usd")] public double ValueUsd { get; set; }
    [JsonPropertyName("total_usd")] public double TotalUsd { get; set; }
    [JsonPropertyName("next_follow_up")] public string NextFollowUp { get; set; } = "";
    [JsonPropertyName("due_date")] public string DueDate { get; set; } = "";
    [JsonPropertyName("valid_until")] public string ValidUntil { get; set; } = "";
    public string Tracking { get; set; } = "";
    public string Notes { get; set; } = "";
    [JsonPropertyName("lead_id")] public string LeadId { get; set; } = "";
    [JsonPropertyName("quote_id")] public string QuoteId { get; set; } = "";
    [JsonPropertyName("invoice_id")] public string InvoiceId { get; set; } = "";
    [JsonPropertyName("paid_at")] public double PaidAt { get; set; }
    public List<BusinessItem> Items { get; set; } = new();
    [JsonPropertyName("updated_at")] public double UpdatedAt { get; set; }

    /// <summary>Lead name, or customer name, or the document number.</summary>
    [JsonIgnore] public string Title => Name.Length > 0 ? Name : Customer.Length > 0 ? Customer : Number;
    /// <summary>Leads use stage; quotes, invoices and orders use status.</summary>
    [JsonIgnore] public string State => Stage.Length > 0 ? Stage : Status;
    [JsonIgnore] public double Amount => Stage.Length > 0 ? ValueUsd : TotalUsd;
    [JsonIgnore] public string AmountText => Amount.ToString("0.00", CultureInfo.InvariantCulture);
    [JsonIgnore] public string RefText => Number.Length > 0 ? Number : "—";
    [JsonIgnore] public string DateText => NextFollowUp.Length > 0 ? NextFollowUp : DueDate.Length > 0 ? DueDate : ValidUntil.Length > 0 ? ValidUntil : "—";
    [JsonIgnore] public string Detail => Contact.Length > 0 ? Contact : Source.Length > 0 ? Source : Tracking;
}

public sealed class BusinessListResult
{
    public bool Ok { get; set; }
    public string Kind { get; set; } = "";
    public List<BusinessRecord> Records { get; set; } = new();
    public int Count { get; set; }
    public string Error { get; set; } = "";
}

public sealed class BusinessFollowUp
{
    public string Id { get; set; } = "";
    public string Name { get; set; } = "";
    [JsonPropertyName("next_follow_up")] public string NextFollowUp { get; set; } = "";
}

public sealed class BusinessFollowUpList
{
    public bool Ok { get; set; }
    public string On { get; set; } = "";
    [JsonPropertyName("follow_ups")] public List<BusinessFollowUp> FollowUps { get; set; } = new();
    public int Count { get; set; }
}

public sealed class BusinessSummary
{
    public bool Ok { get; set; }
    [JsonPropertyName("open_leads")] public int OpenLeads { get; set; }
    [JsonPropertyName("follow_ups_due")] public int FollowUpsDue { get; set; }
    [JsonPropertyName("follow_ups")] public List<BusinessFollowUp> FollowUps { get; set; } = new();
    [JsonPropertyName("unpaid_invoices")] public int UnpaidInvoices { get; set; }
    [JsonPropertyName("unpaid_total_usd")] public double UnpaidTotalUsd { get; set; }
    [JsonPropertyName("open_orders")] public int OpenOrders { get; set; }
    public int Quotes { get; set; }

    [JsonIgnore] public string Line => string.Format(CultureInfo.InvariantCulture,
        "Open leads {0} · follow-ups due {1} · unpaid invoices {2} (${3:0.00}) · open orders {4} · quotes {5}",
        OpenLeads, FollowUpsDue, UnpaidInvoices, UnpaidTotalUsd, OpenOrders, Quotes);
}

/// <summary>K7: typed access to the local business records (leads, quotes, invoices, orders).</summary>
public sealed class BusinessClient
{
    private readonly BridgeClient _bridge;

    public BusinessClient(BridgeClient bridge) { _bridge = bridge; }

    public static BusinessListResult ParseList(JsonElement data)
    {
        if (data.ValueKind != JsonValueKind.Object) throw new BridgeException("bad_business", "The business record reply is not an object.");
        return data.Deserialize<BusinessListResult>(BridgeClient.Json) ?? new BusinessListResult();
    }

    public static BusinessFollowUpList ParseFollowUps(JsonElement data)
    {
        if (data.ValueKind != JsonValueKind.Object) throw new BridgeException("bad_business", "The follow-up reply is not an object.");
        return data.Deserialize<BusinessFollowUpList>(BridgeClient.Json) ?? new BusinessFollowUpList();
    }

    public static BusinessSummary ParseSummary(JsonElement data)
    {
        if (data.ValueKind != JsonValueKind.Object) throw new BridgeException("bad_business", "The business summary reply is not an object.");
        return data.Deserialize<BusinessSummary>(BridgeClient.Json) ?? new BusinessSummary();
    }

    /// <summary>Reads the saved record from a business.save reply; a reply with no record is an error.</summary>
    public static BusinessRecord ParseSaved(JsonElement data)
    {
        if (data.ValueKind != JsonValueKind.Object || !data.TryGetProperty("record", out var record) || record.ValueKind != JsonValueKind.Object)
            throw new BridgeException("bad_business", "The business save reply has no record.");
        return record.Deserialize<BusinessRecord>(BridgeClient.Json) ?? new BusinessRecord();
    }

    public async Task<BusinessListResult> ListAsync(string kind, string status = "", int limit = 100, CancellationToken ct = default)
    {
        var r = await _bridge.CallAsync("business.list", new Dictionary<string, object?> { ["kind"] = kind, ["status"] = status, ["limit"] = limit }, TimeSpan.FromSeconds(20), ct).ConfigureAwait(false);
        return ParseList(r);
    }

    public async Task<BusinessFollowUpList> FollowUpsAsync(string? on = null, CancellationToken ct = default)
    {
        var r = await _bridge.CallAsync("business.follow_ups", new Dictionary<string, object?> { ["on"] = on }, TimeSpan.FromSeconds(20), ct).ConfigureAwait(false);
        return ParseFollowUps(r);
    }

    public async Task<BusinessSummary> SummaryAsync(CancellationToken ct = default)
    {
        var r = await _bridge.CallAsync("business.summary", new { }, TimeSpan.FromSeconds(20), ct).ConfigureAwait(false);
        return ParseSummary(r);
    }

    public async Task<BusinessRecord> SaveAsync(string kind, IReadOnlyDictionary<string, object?> record, CancellationToken ct = default)
    {
        var r = await _bridge.CallAsync("business.save", new Dictionary<string, object?> { ["kind"] = kind, ["record"] = record }, TimeSpan.FromSeconds(20), ct).ConfigureAwait(false);
        return ParseSaved(r);
    }

    public async Task DeleteAsync(string kind, string id, CancellationToken ct = default)
    {
        await _bridge.CallAsync("business.delete", new Dictionary<string, object?> { ["kind"] = kind, ["id"] = id }, TimeSpan.FromSeconds(20), ct).ConfigureAwait(false);
    }
}
