using System.Text.Json;
using Jarvis.Core.Bridge;

namespace Jarvis.Core.Features;

/// <summary>
/// Feature switches for the C# host, read once from the sidecar (features.json).
/// With no bridge values, the switches of the groups that were built here (H1-H5)
/// use the same "on" default as the Python FeatureStore.
/// </summary>
public sealed class FeatureFlags
{
    private static readonly HashSet<string> BuiltGroupDefaults = new(StringComparer.OrdinalIgnoreCase) { "H1", "H2", "H3", "H4", "H5", "H6", "H7", "B1", "B2", "B3", "B4", "B5", "B6", "B7", "A1", "A2", "A3", "A4", "A5", "A6", "A7", "A8", "E1", "E2", "E3", "E4", "E5", "E6", "C1", "C2", "C3", "C4", "C5", "C6", "D1", "D2", "D3", "D4", "F1", "F2", "F3", "F4", "G1", "G2", "G3", "G4", "I1", "I2", "J4", "J5", "J6", "K1", "K2", "K3", "K4", "K5", "K6", "K7", "K8", "K9", "K10", "K11", "K12", "K13", "K14" };
    private readonly IReadOnlyDictionary<string, bool>? _values;

    public FeatureFlags(IReadOnlyDictionary<string, bool>? values = null) { _values = values; }

    public bool IsEnabled(string featureId)
    {
        string id = (featureId ?? "").Trim().ToUpperInvariant();
        if (_values is not null)
        {
            foreach (var pair in _values)
                if (pair.Key.Equals(id, StringComparison.OrdinalIgnoreCase)) return pair.Value;
            return false;
        }
        return BuiltGroupDefaults.Contains(id);
    }

    public static FeatureFlags FromJson(JsonElement features)
    {
        var map = new Dictionary<string, bool>(StringComparer.OrdinalIgnoreCase);
        if (features.ValueKind == JsonValueKind.Object)
        {
            foreach (var prop in features.EnumerateObject())
                if (prop.Value.ValueKind is JsonValueKind.True or JsonValueKind.False) map[prop.Name] = prop.Value.GetBoolean();
        }
        return new FeatureFlags(map);
    }

    public static FeatureFlags FromBridge(BridgeClient bridge)
    {
        try
        {
            var data = bridge.CallAsync("features.get", null, TimeSpan.FromSeconds(20)).GetAwaiter().GetResult();
            if (data.ValueKind == JsonValueKind.Object && data.TryGetProperty("features", out var features))
                return FromJson(features);
        }
        catch { /* keep the built-group defaults when the catalog is not readable */ }
        return new FeatureFlags();
    }
}
