using System.Text.RegularExpressions;
using Content.IntegrationTests.Fixtures;
using Content.Shared._RMC14.Rules;
using Content.Shared.Maps;
using Robust.Shared.ContentPack;
using Robust.Shared.Prototypes;

namespace Content.IntegrationTests.CMU14.Round;

[TestFixture]
public sealed class CMUPlanetStationConfigTest : GameTest
{
    private static readonly Regex StationId = new(@"type: BecomesStation\r?\n\s+id: (?<id>\S+)", RegexOptions.Compiled);

    // Reads the map files as text, because loading every planet takes far too long.
    [Test]
    public async Task PlanetsInRotationConfigureTheStationsInTheirMaps()
    {
        await Server.WaitAssertion(() =>
        {
            var resources = Server.ResolveDependency<IResourceManager>();
            var checkedStations = 0;
            using var _ = Assert.EnterMultipleScope();
            foreach (var proto in SProtoMan.EnumeratePrototypes<EntityPrototype>())
            {
                if (!proto.TryComp<RMCPlanetMapPrototypeComponent>(out var planet, SEntMan.ComponentFactory) || !planet.InRotation)
                    continue;

                var map = SProtoMan.Index<GameMapPrototype>(planet.MapId);
                // Upper and lower levels may use other ids, because they fall back to the main map's station.
                foreach (Match match in StationId.Matches(resources.ContentFileReadAllText(map.MapPath)))
                {
                    checkedStations++;
                    Assert.That(map.Stations.Keys, Does.Contain(match.Groups["id"].Value),
                        $"{map.ID} has no station config for the station in {map.MapPath}. Ids are case-sensitive.");
                }
            }

            Assert.That(checkedStations, Is.GreaterThan(0));
        });
    }
}
