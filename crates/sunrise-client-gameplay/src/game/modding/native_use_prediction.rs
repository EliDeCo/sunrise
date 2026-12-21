//! The client's open use prediction (`BlockStatePredictionHandler.startPredicting`) and mods' writes in it.
use crate::game::ClientGame;
use mod_api::{BlockUpdateFlags, Hand};
use sunrise_core::position::BlockPos;
use sunrise_gameplay_common::game::cake_eligibility::CakeEligibilityGameExt1 as _;
use sunrise_gameplay_common::game::commands_common::Slot;
use sunrise_gameplay_common::game::native_server::inventory_slot;
use sunrise_gameplay_common::game::remote::dry_level::DryLevel;
use sunrise_gameplay_common::game::side_ops::modapi_hooks::UsePrediction;
use sunrise_items::items::ItemStack;
use sunrise_world::registry::BlockStateId;

impl ClientGame<'_> {
    /// Runs `run` with a use of the block at `click` predicting under `sequence`.
    pub(in crate::game) fn with_use_prediction<T>(
        &mut self,
        sequence: i32,
        click: [i32; 3],
        run: impl FnOnce(&mut Self) -> T,
    ) -> T {
        let open = UsePrediction {
            sequence,
            click,
            ..UsePrediction::default()
        };
        let outer = self
            .client
            .remote
            .as_mut()
            .and_then(|r| r.use_prediction.replace(open));
        let result = run(self);
        if let Some(remote) = &mut self.client.remote {
            remote.use_prediction = outer;
        }
        result
    }

    pub(in crate::game) fn use_prediction(&self) -> Option<UsePrediction> {
        self.client.remote.as_ref()?.use_prediction
    }

    /// `ClientLevel.setBlock` while predicting: the write and its shape updates, each kept for the ack.
    pub fn predict_set_block(
        &mut self,
        lp: &mut crate::game::ClientTurn,
        pos: [i32; 3],
        state: BlockStateId,
        flags: BlockUpdateFlags,
    ) -> bool {
        let Some(open) = self.use_prediction() else {
            return false;
        };
        let [x, y, z] = pos;
        if !lp.common.lv.world.is_loaded_at(x, y, z) {
            return false;
        }
        let at = BlockPos::new(x, y, z);
        let Some(changes) = self.with_block_use_level(lp, |b, level, live| {
            let mut dry = DryLevel::new(level);
            dry.reads = Some(live);
            let mut ticks = sunrise_world::level::Ticks::default();
            b.set_block(&mut dry, &mut ticks, at, state, flags.bits())
                .then(|| dry.changed.into_iter().collect::<Vec<_>>())
        }) else {
            return false;
        };
        let click = BlockPos::new(open.click[0], open.click[1], open.click[2]);
        if changes.iter().any(|&(changed, _)| changed == click)
            && let Some(open) = self
                .client
                .remote
                .as_mut()
                .and_then(|r| r.use_prediction.as_mut())
        {
            open.wrote_click = true;
        }
        self.predict_blocks(lp, &changes, open.sequence);
        true
    }

    /// `Inventory.setItem` while predicting; the server's slot sync alone corrects it, as vanilla's.
    pub fn predict_set_inventory_slot(
        &mut self,
        lp: &mut crate::game::ClientTurn,
        slot: u32,
        stack: Option<ItemStack>,
    ) -> bool {
        if self.use_prediction().is_none() {
            return false;
        }
        let main = slot as usize == lp.common.pl.selected;
        if !self.client_set_inventory_slot(lp, slot, stack.filter(|s| s.count > 0)) {
            return false;
        }
        if let Some(open) = self
            .client
            .remote
            .as_mut()
            .and_then(|r| r.use_prediction.as_mut())
        {
            open.wrote_main |= main;
            open.wrote_off |= inventory_slot(slot) == Some(Slot::Offhand);
        }
        true
    }

    /// `Inventory.setItem` on this client's player, by `inventory_slot`'s numbers; false past them.
    pub(in crate::game) fn client_set_inventory_slot(
        &mut self,
        lp: &mut crate::game::ClientTurn,
        slot: u32,
        stack: Option<ItemStack>,
    ) -> bool {
        match inventory_slot(slot) {
            Some(Slot::Inv(i)) => lp.common.pl.inventory[i] = stack,
            Some(Slot::Armor(i)) => lp.common.pl.armor[i] = stack,
            Some(Slot::Offhand) => lp.common.pl.offhand = stack,
            Some(Slot::Equipment(i)) => {
                lp.common.pl.equipment.set(i, stack);
            }
            _ => return false,
        }
        true
    }

    /// Re-reads `held` when a mod's predicted write changed this hand's slot.
    pub(in crate::game) fn refresh_predicted_held(
        &mut self,
        lp: &mut crate::game::ClientTurn,
        hand: Hand,
        held: &mut Option<ItemStack>,
    ) {
        if self
            .use_prediction()
            .is_some_and(|open| open.wrote_hand(hand))
        {
            *held = self.with_hand(lp, hand, |g, lp| g.held(&lp.common).cloned());
        }
    }
}

use sunrise_gameplay_common::game::held_items::HeldItemsGameExt1 as _;
