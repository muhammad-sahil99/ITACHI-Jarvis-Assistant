using System.Globalization;

namespace Jarvis.Core.Business;

/// <summary>One row of the Business grid: the record id and the six cells the view shows.</summary>
public sealed record BusinessRow(string Id, string[] Cells);

/// <summary>
/// K7: the logic behind the Business view, kept out of WinForms so tests can run it.
/// It holds the editor fields, builds the save payload for a new or changed record,
/// names and builds the one-click step for the selected record, and filters rows
/// for the search box. It never writes files; the view sends payloads to business.save.
/// </summary>
public sealed class BusinessEditor
{
    public string Kind { get; private set; } = "leads";
    public BusinessRecord? Editing { get; private set; }

    public string Name { get; set; } = "";
    public string Extra { get; set; } = "";
    public string Source { get; set; } = "";
    public string ValueText { get; set; } = "";
    public string Status { get; set; } = "";
    public string Date { get; set; } = "";
    public string Lines { get; set; } = "";

    public static string[] Statuses(string kind) => kind switch
    {
        "leads" => BusinessActions.LeadStages,
        "quotes" => BusinessActions.QuoteStatuses,
        "invoices" => BusinessActions.InvoiceStatuses,
        _ => BusinessActions.OrderStatuses,
    };

    public static string Singular(string kind) => kind == "leads" ? "lead" : kind[..^1];

    public string Title => (Editing is null ? "NEW " : "EDIT ") + Singular(Kind).ToUpperInvariant()
        + (Editing is not null && Editing.Number.Length > 0 ? " · " + Editing.Number : "");

    /// <summary>Clears the form for a new record with the default status and due date.</summary>
    public void StartNew(string kind, DateTime today)
    {
        Kind = kind;
        Editing = null;
        Name = Extra = Source = ValueText = Lines = "";
        Status = kind switch { "leads" => "new", "quotes" => "draft", "invoices" => "draft", _ => "placed" };
        // Only quotes and invoices have a date field; leads and orders start with none.
        Date = kind is "quotes" or "invoices" ? BusinessActions.DefaultDueDate(today) : "";
    }

    /// <summary>Fills the form from a saved record bound to the record id.</summary>
    public void Load(string kind, BusinessRecord record)
    {
        Kind = kind;
        Editing = record;
        Name = kind == "leads" ? record.Name : record.Customer;
        Extra = kind switch { "leads" => record.Contact, "orders" => record.Tracking, _ => record.Notes };
        Source = record.Source;
        Date = kind switch { "leads" => record.NextFollowUp, "quotes" => record.ValidUntil, "invoices" => record.DueDate, _ => "" };
        ValueText = kind == "leads" ? record.ValueUsd.ToString("0.##", CultureInfo.InvariantCulture) : "";
        Lines = kind == "leads" ? record.Notes : BusinessActions.ItemsText(record.Items);
        string state = record.State.ToLowerInvariant();
        string[] allowed = Statuses(kind);
        Status = allowed.Contains(state) ? state : allowed[0];
    }

    /// <summary>The quick-step button text for the selected record, or empty when there is no step.</summary>
    public string ActionLabel
    {
        get
        {
            if (Editing is null) return "";
            return Kind switch
            {
                "leads" => BusinessActions.NextLeadStage(Editing.State) is not null ? "ADVANCE STAGE" : "",
                "quotes" => Editing.Items.Count > 0 ? "MAKE INVOICE" : "",
                "invoices" => Editing.State.ToLowerInvariant() != "paid" ? "MARK PAID" : "",
                "orders" => BusinessActions.NextOrderStatus(Editing.State) is not null ? "ADVANCE ORDER" : "",
                _ => "",
            };
        }
    }

    /// <summary>Checks the form and builds the business.save payload for a new or changed record.</summary>
    public bool TryBuildPayload(out string kind, out Dictionary<string, object?> payload, out string error)
    {
        kind = Kind;
        payload = new Dictionary<string, object?>();
        error = "";
        if (Kind == "leads")
        {
            double value = 0;
            string valueText = ValueText.Trim().Replace(",", ".");
            if (valueText.Length > 0 && (!double.TryParse(valueText, NumberStyles.Float, CultureInfo.InvariantCulture, out value) || value < 0))
            { error = "Value must be a number of 0 or more."; return false; }
            if (Name.Trim().Length == 0) { error = "Lead name is required."; return false; }
            payload = BusinessActions.LeadPayload(Editing, Name, Extra, Source, Status, value, Date, Lines);
            return true;
        }
        if (Name.Trim().Length == 0) { error = "Customer is required."; return false; }
        if (!BusinessActions.TryParseItems(Lines, out var items, out error)) return false;
        bool order = Kind == "orders";
        payload = BusinessActions.DocumentPayload(Kind, Editing, Name, Status, Date, order ? Extra : "", order ? "" : Extra, items);
        return true;
    }

    /// <summary>
    /// Builds the payload for the one-click step of the selected record.
    /// <paramref name="kind"/> is the list to save in; <paramref name="switchTo"/> is set when
    /// the view must move to another list (quote → invoice). Returns false with an error when the step cannot run.
    /// </summary>
    public bool TryBuildAction(DateTime today, out string kind, out Dictionary<string, object?> payload, out string switchTo, out string note, out string error)
    {
        kind = Kind;
        payload = new Dictionary<string, object?>();
        switchTo = "";
        note = "";
        error = "";
        if (Editing is null) { error = "Pick a record first."; return false; }
        switch (Kind)
        {
            case "leads":
            {
                string? next = BusinessActions.NextLeadStage(Editing.State);
                if (next is null) { error = "This lead is already won or lost."; return false; }
                payload = BusinessActions.AdvanceLead(Editing, next);
                note = $"Lead moved to {next}.";
                return true;
            }
            case "orders":
            {
                string? next = BusinessActions.NextOrderStatus(Editing.State);
                if (next is null) { error = "This order is already delivered or cancelled."; return false; }
                payload = BusinessActions.AdvanceOrder(Editing, next);
                note = $"Order moved to {next}.";
                return true;
            }
            case "quotes":
            {
                if (Editing.Items.Count == 0) { error = "Add at least one item line and save the quote first."; return false; }
                string due = BusinessActions.DefaultDueDate(today);
                kind = "invoices";
                switchTo = "invoices";
                payload = BusinessActions.InvoiceFromQuote(Editing, due);
                note = $"Invoice created from quote {Editing.Number}. Due {due}.";
                return true;
            }
            default:
                if (Editing.State.ToLowerInvariant() == "paid") { error = "This invoice is already paid."; return false; }
                payload = BusinessActions.InvoicePaid(Editing);
                note = "Invoice marked paid. No payment was taken here.";
                return true;
        }
    }

    /// <summary>Grid rows for the current list, filtered by the search text (any cell, case-insensitive).</summary>
    public static List<BusinessRow> Rows(IEnumerable<BusinessRecord> records, bool followUps, string? query, string? followUpDay)
    {
        var rows = new List<BusinessRow>();
        string q = (query ?? "").Trim().ToLowerInvariant();
        foreach (var row in records)
        {
            string[] cells = followUps
                ? new[] { "—", row.Name, "follow-up", "—", row.NextFollowUp.Length > 0 ? row.NextFollowUp : "—", "due " + (string.IsNullOrEmpty(followUpDay) ? "today" : followUpDay) }
                : new[] { row.RefText, row.Title, row.State, row.AmountText, row.DateText, row.Detail };
            if (q.Length > 0 && !string.Join(" ", cells).ToLowerInvariant().Contains(q)) continue;
            rows.Add(new BusinessRow(row.Id, cells));
        }
        return rows;
    }
}
