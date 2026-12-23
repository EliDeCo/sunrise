use super::client_pick::ClientPickEntityAccess;
use sunrise_gameplay_common::game::api_values::TryIntoApi;

impl crate::game::ClientGame<'_> {
    /// Asks a mod thrown projectile's parts about entity event `id`; true when one took it.
    pub(in crate::game) fn ask_handle_entity_event(
        &mut self,
        lp: &mut crate::game::ClientTurn,
        entity_id: i32,
        key: sunrise_sim::store::key::EntityKey,
        id: u8,
    ) -> bool {
        if !mod_api::__private::has_part_hook(mod_api::HookId::HandleEntityEvent) {
            return false;
        }
        let Some(subject) = self.client_entity_ref(key) else {
            return false;
        };
        let stack: Option<mod_api::ItemStack> = lp
            .common
            .lv
            .bodies
            .projectiles
            .get(key)
            .and_then(|pr| pr.drawn_item())
            .and_then(|stack| stack.try_into_api().ok());
        // Match Java's `Entity.random` (`RandomSource.create()` per entity) rather than
        // advancing `ClientLevel.random`.
        let mut random = self
            .client
            .remote
            .as_mut()
            .and_then(|r| r.entity_event_randoms.remove(&entity_id))
            .unwrap_or_else(|| {
                let fresh = sunrise_level::random_source::entity();
                mod_api::LegacyRandomSource::from(<(u64, Option<f64>)>::from(&fresh))
            });
        let mut handled = false;
        {
            let mut access = ClientPickEntityAccess {
                at: crate::game::client_side::ClientAt { g: self, lp },
                subject,
            };
            native_handle_entity_event(mod_api::__private::HandleEntityEventCall {
                subject: mod_api::EntityClientScope::new(&mut access),
                id,
                stack: stack.as_ref(),
                random: &mut random,
                handled: &mut handled,
            });
        }
        if lp.common.lv.bodies.projectiles.contains(key)
            && let Some(r) = self.client.remote.as_mut()
        {
            r.entity_event_randoms.insert(entity_id, random);
        }
        handled
    }
}

pub(in crate::game) fn native_handle_entity_event(
    call: mod_api::__private::HandleEntityEventCall<'_>,
) {
    crate::game::native_hooks::fire::fire_handle_entity_event(call);
}
