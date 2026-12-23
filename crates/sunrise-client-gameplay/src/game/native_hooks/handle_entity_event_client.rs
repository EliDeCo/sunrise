use super::client_pick::ClientPickEntityAccess;
use sunrise_gameplay_common::game::api_values::TryIntoApi;

impl crate::game::ClientGame<'_> {
    /// Asks a mod thrown projectile's parts about entity event `id`; true when one took it.
    pub(in crate::game) fn ask_handle_entity_event(
        &mut self,
        lp: &mut crate::game::ClientTurn,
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
        // Match Java's `Entity.random` (`ColdBase.random` on the replica) rather than
        // advancing `ClientLevel.random`.
        let Some(mut random) = self.client.replica_store.random_mut(key).cloned() else {
            log::warn!("handle_entity_event: replica {key:?} missing from replica_store");
            return false;
        };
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
                random: &mut mod_api::__private::BorrowedRandom(&mut random),
                handled: &mut handled,
            });
        }
        if let Some(slot) = self.client.replica_store.random_mut(key) {
            *slot = random;
        }
        handled
    }
}

pub(in crate::game) fn native_handle_entity_event(
    call: mod_api::__private::HandleEntityEventCall<'_>,
) {
    crate::game::native_hooks::fire::fire_handle_entity_event(call);
}
