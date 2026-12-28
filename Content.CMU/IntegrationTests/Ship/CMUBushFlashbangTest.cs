using Content.Shared.Storage.EntitySystems;
using Content.Shared.Trigger.Components;
using Content.Shared.Trigger.Systems;
using Robust.Shared.GameObjects;

namespace Content.IntegrationTests.CMU14.Ship;

/// <summary>
///     Flashbangs can be primed on the USS Bush before a hijack while other grenades can't, and they
///     are still stored like any other grenade.
/// </summary>
[TestFixture]
public sealed class CMUBushFlashbangTest
{
    [TestCase("RMCGrenadeFlashBang", true)]
    [TestCase("CMUGrenadeFlashBangRed", true)]
    [TestCase("CMGrenadeHighExplosive", false)]
    [TestCase("CMU14TearGasGrenade", false)]
    public async Task OnlyFlashbangsPrimeOnTheBushBeforeHijack(string grenadeId, bool primes)
    {
        await using var pair = await PoolManager.GetServerClient();
        var server = pair.Server;
        var map = await pair.CreateTestMap();
        var entities = server.EntMan;

        await server.WaitAssertion(() =>
        {
            server.System<MetaDataSystem>().SetEntityName(map.Grid, "USSBush");
            var user = entities.SpawnEntity("CMMobHuman", map.GridCoords);
            var grenade = entities.SpawnEntity(grenadeId, map.GridCoords);

            server.System<TriggerSystem>().Trigger(grenade, user, "startTimer");
            Assert.That(entities.HasComponent<ActiveTimerTriggerComponent>(grenade), Is.EqualTo(primes));

            entities.DeleteEntity(grenade);
            entities.DeleteEntity(user);
        });

        await pair.CleanReturnAsync();
    }

    [Test]
    public async Task FlashbangsFitGrenadeStorage(
        [Values("RMCGrenadeFlashBang", "CMUGrenadeFlashBangRed")] string grenadeId,
        [Values("RMCBeltGrenade", "RMCPouchExplosive", "CMBeltSecurityMP")] string storageId)
    {
        await using var pair = await PoolManager.GetServerClient();
        var server = pair.Server;
        var map = await pair.CreateTestMap();
        var entities = server.EntMan;

        await server.WaitAssertion(() =>
        {
            var storage = entities.SpawnEntity(storageId, map.GridCoords);
            var grenade = entities.SpawnEntity(grenadeId, map.GridCoords);

            Assert.That(server.System<SharedStorageSystem>().CanInsert(storage, grenade, out var reason), Is.True,
                $"{grenadeId} doesn't fit in {storageId}: {reason}");

            entities.DeleteEntity(grenade);
            entities.DeleteEntity(storage);
        });

        await pair.CleanReturnAsync();
    }
}
