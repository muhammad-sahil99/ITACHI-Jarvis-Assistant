using System.Text.Json;
using Jarvis.Core.Bridge;

namespace Jarvis.Core.Actions;

public enum LedgerState { Failed, Unknown, Verified }

public sealed record LedgerEntry(
    string Fingerprint, string Method, string Target, string State, string Agent, string Detail,
    DateTimeOffset At, DateTimeOffset ExpiresAt);

/// <summary>
/// H2: a small JSON file that remembers method+target+args fingerprints across
/// turns and restarts. A verified fingerprint is not repeated; a failed or
/// unconfirmed one is not retried. Entries expire after a time window.
/// </summary>
public sealed class IdempotencyLedger
{
    private readonly string _path;
    private readonly object _sync = new();
    private readonly Dictionary<string, LedgerEntry> _entries;
    private readonly Func<DateTimeOffset> _clock;
    private readonly TimeSpan _ttl;

    public IdempotencyLedger(string path, TimeSpan? ttl = null, Func<DateTimeOffset>? clock = null)
    {
        _path = path;
        _ttl = ttl ?? TimeSpan.FromHours(12);
        _clock = clock ?? (() => DateTimeOffset.UtcNow);
        _entries = Load();
    }

    public string Path => _path;

    private Dictionary<string, LedgerEntry> Load()
    {
        var map = new Dictionary<string, LedgerEntry>(StringComparer.Ordinal);
        if (!File.Exists(_path)) return map;
        try
        {
            var entries = JsonSerializer.Deserialize<List<LedgerEntry>>(File.ReadAllText(_path), BridgeClient.Json) ?? new();
            var now = _clock();
            foreach (var e in entries)
                if (!string.IsNullOrEmpty(e.Fingerprint) && e.ExpiresAt > now) map[e.Fingerprint] = e;
        }
        catch { /* a damaged ledger is treated as empty; it is a guard, not user data */ }
        return map;
    }

    public LedgerEntry? Find(string fingerprint)
    {
        lock (_sync)
        {
            Prune();
            return _entries.TryGetValue(fingerprint, out var entry) ? entry : null;
        }
    }

    public void Record(string fingerprint, string method, string target, LedgerState state, string agent, string detail)
    {
        lock (_sync)
        {
            var now = _clock();
            string shortDetail = detail.Length > 300 ? detail[..300] : detail;
            _entries[fingerprint] = new LedgerEntry(fingerprint, method, target, state.ToString(), agent, shortDetail, now, now.Add(_ttl));
            Save();
        }
    }

    public int Count
    {
        get { lock (_sync) { Prune(); return _entries.Count; } }
    }

    private void Prune()
    {
        var now = _clock();
        foreach (var key in _entries.Where(p => p.Value.ExpiresAt <= now).Select(p => p.Key).ToList())
            _entries.Remove(key);
    }

    private void Save()
    {
        try
        {
            string? dir = System.IO.Path.GetDirectoryName(System.IO.Path.GetFullPath(_path));
            if (!string.IsNullOrEmpty(dir)) Directory.CreateDirectory(dir);
            string json = JsonSerializer.Serialize(_entries.Values.OrderBy(e => e.At).ToList(), BridgeClient.Json);
            string tmp = _path + ".tmp";
            File.WriteAllText(tmp, json);
            File.Move(tmp, _path, true);
        }
        catch { /* never crash an action because the guard file could not be written */ }
    }
}
