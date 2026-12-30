using System.Globalization;

namespace Jarvis.Core.Business;

/// <summary>
/// K7: payload builders and small rules for the Business screen. The store in
/// business.py replaces a record on save, so every builder copies the fields
/// the screen does not edit (source, history links, notes). Nothing here writes
/// files or touches the bridge; the screen sends the payload to business.save.
/// </summary>
public static class BusinessActions
{
    public static readonly string[] LeadStages = { "new", "contacted", "qualified", "won", "lost" };
    public static readonly string[] QuoteStatuses = { "draft", "sent", "accepted", "declined" };
    public static readonly string[] InvoiceStatuses = { "draft", "sent", "paid", "overdue" };
    public static readonly string[] OrderStatuses = { "placed", "paid", "shipped", "delivered", "cancelled" };

    /// <summary>The next step of an open lead, or null when the lead is won or lost.</summary>
    public static string? NextLeadStage(string? stage) => (stage ?? "").Trim().ToLowerInvariant() switch
    {
        "new" => "contacted", "contacted" => "qualified", "qualified" => "won", _ => null,
    };

    /// <summary>The next step of an open order, or null when it is delivered or cancelled.</summary>
    public static string? NextOrderStatus(string? status) => (status ?? "").Trim().ToLowerInvariant() switch
    {
        "placed" => "paid", "paid" => "shipped", "shipped" => "delivered", _ => null,
    };

    /// <summary>Due date used for a new quote or invoice: 14 days from today.</summary>
    public static string DefaultDueDate(DateTime today) => today.AddDays(14).ToString("yyyy-MM-dd", CultureInfo.InvariantCulture);

    /// <summary>Items as text for the editor: one line per item — description | qty | price.</summary>
    public static string ItemsText(IEnumerable<BusinessItem> items) => string.Join("\r\n",
        items.Select(i => string.Format(CultureInfo.InvariantCulture, "{0} | {1:0.##} | {2:0.00}", i.Description, i.Qty, i.UnitPriceUsd)));

    /// <summary>Reads editor item lines. A bad line is reported in <paramref name="error"/> and nothing is returned.</summary>
    public static bool TryParseItems(string? text, out List<BusinessItem> items, out string error)
    {
        items = new();
        error = "";
        foreach (var raw in (text ?? "").Split(new[] { '\r', '\n' }, StringSplitOptions.RemoveEmptyEntries))
        {
            string line = raw.Trim();
            if (line.Length == 0) continue;
            string[] parts = line.Split('|');
            if (parts.Length < 3) { error = $"Line '{line}' needs: description | quantity | price."; items.Clear(); return false; }
            string description = parts[0].Trim();
            if (description.Length == 0) { error = $"Line '{line}' needs a description before the first '|'."; items.Clear(); return false; }
            if (!double.TryParse(parts[1].Trim(), NumberStyles.Float, CultureInfo.InvariantCulture, out double qty) || qty <= 0)
            { error = $"Quantity in '{line}' must be a number greater than 0."; items.Clear(); return false; }
            if (!double.TryParse(parts[2].Trim(), NumberStyles.Float, CultureInfo.InvariantCulture, out double price) || price < 0)
            { error = $"Price in '{line}' must be a number of 0 or more."; items.Clear(); return false; }
            items.Add(new BusinessItem { Description = description, Qty = qty, UnitPriceUsd = price, LineTotalUsd = Math.Round(qty * price, 2) });
        }
        if (items.Count == 0) { error = "Add at least one item line: description | quantity | price."; return false; }
        return true;
    }

    /// <summary>business.save payload for a lead. A new lead has no id; an edit keeps the id and source.</summary>
    public static Dictionary<string, object?> LeadPayload(BusinessRecord? existing, string name, string contact, string source, string stage, double valueUsd, string nextFollowUp, string notes)
    {
        var payload = new Dictionary<string, object?>
        {
            ["name"] = name, ["contact"] = contact, ["source"] = source ?? "", ["stage"] = stage,
            ["value_usd"] = valueUsd, ["next_follow_up"] = nextFollowUp, ["notes"] = notes ?? "",
        };
        if (!string.IsNullOrEmpty(existing?.Id)) payload["id"] = existing!.Id;
        return payload;
    }

    /// <summary>business.save payload for a quote, invoice or order. Links to other records are kept on edit.</summary>
    public static Dictionary<string, object?> DocumentPayload(string kind, BusinessRecord? existing, string customer, string status, string date, string tracking, string notes, IReadOnlyList<BusinessItem> items)
    {
        var payload = new Dictionary<string, object?>
        {
            ["customer"] = customer, ["status"] = status, ["items"] = ItemsPayload(items), ["notes"] = notes ?? "",
        };
        switch (kind)
        {
            case "quotes": payload["valid_until"] = date ?? ""; payload["lead_id"] = existing?.LeadId ?? ""; break;
            case "invoices": payload["due_date"] = date ?? ""; payload["quote_id"] = existing?.QuoteId ?? ""; break;
            case "orders": payload["tracking"] = tracking ?? ""; payload["invoice_id"] = existing?.InvoiceId ?? ""; payload["note"] = ""; break;
        }
        if (!string.IsNullOrEmpty(existing?.Id)) payload["id"] = existing!.Id;
        return payload;
    }

    public static List<Dictionary<string, object?>> ItemsPayload(IEnumerable<BusinessItem> items) =>
        items.Select(i => new Dictionary<string, object?> { ["description"] = i.Description, ["qty"] = i.Qty, ["unit_price_usd"] = i.UnitPriceUsd }).ToList();

    /// <summary>An invoice made from a quote: same customer and items, draft status, linked to the quote.</summary>
    public static Dictionary<string, object?> InvoiceFromQuote(BusinessRecord quote, string dueDate) => new()
    {
        ["customer"] = quote.Customer,
        ["status"] = "draft",
        ["due_date"] = dueDate ?? "",
        ["quote_id"] = quote.Id,
        ["notes"] = quote.Number.Length > 0 ? "From quote " + quote.Number : "From quote",
        ["items"] = ItemsPayload(quote.Items),
    };

    /// <summary>business.save payload that marks an invoice paid; all other fields stay the same.</summary>
    public static Dictionary<string, object?> InvoicePaid(BusinessRecord invoice) =>
        DocumentPayload("invoices", invoice, invoice.Customer, "paid", invoice.DueDate, "", invoice.Notes, invoice.Items);

    /// <summary>business.save payload for a lead moved to its next stage; all other fields stay the same.</summary>
    public static Dictionary<string, object?> AdvanceLead(BusinessRecord lead, string nextStage) =>
        LeadPayload(lead, lead.Name, lead.Contact, lead.Source, nextStage, lead.ValueUsd, lead.NextFollowUp, lead.Notes);

    /// <summary>business.save payload for an order moved to its next status; all other fields stay the same.</summary>
    public static Dictionary<string, object?> AdvanceOrder(BusinessRecord order, string nextStatus) =>
        DocumentPayload("orders", order, order.Customer, nextStatus, order.DueDate, order.Tracking, "", order.Items);
}
