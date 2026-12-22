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

/// A slot a mod wrote while predicting: what the server last said it holds, until it says more.
#[derive(Clone, Debug)]
pub(in crate::game) struct SlotPrediction {
    sequence: i32,
    authoritative: Option<ItemStack>,
    predicted: Option<ItemStack>,
}

/// The `inventory_slot` number of a menu slot index that is one of the player's own slots.
pub(in crate::game) fn player_slot_number(menu_slot: usize) -> Option<u32> {
    match menu_slot {
        0..36 => Some(menu_slot as u32),
        500..504 => Some(39 - (menu_slot - 500) as u32),
        504 => Some(40),
        _ => None,
    }
}

impl ClientGame<'_> {
    /// Runs `run` with a use of the block at `click` predicting under `sequence`.
    pub fn with_use_prediction<T>(
        &mut self,
        lp: &mut crate::game::ClientTurn,
        sequence: i32,
        click: [i32; 3],
        run: impl FnOnce(&mut Self, &mut crate::game::ClientTurn) -> T,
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
        let result = run(self, lp);
        let closed = self
            .client
            .remote
            .as_mut()
            .and_then(|r| std::mem::replace(&mut r.use_prediction, outer));
        if closed.is_some_and(|closed| closed.dropped) {
            self.abandon_use_prediction(lp, sequence);
        }
        result
    }

    pub(in crate::game) fn use_prediction(&self) -> Option<UsePrediction> {
        self.client.remote.as_ref()?.use_prediction
    }

    /// The open use's request will get no ack: a mod canceled its send.
    pub(in crate::game) fn mark_use_dropped(&mut self) {
        if let Some(open) = self
            .client
            .remote
            .as_mut()
            .and_then(|r| r.use_prediction.as_mut())
        {
            open.dropped = true;
        }
    }

    /// Settles what only `sequence` predicted back to what the server holds, as its ack would.
    pub(in crate::game) fn abandon_use_prediction(
        &mut self,
        lp: &mut crate::game::ClientTurn,
        sequence: i32,
    ) {
        if let Err(error) = self.settle_predictions(lp, sequence, |at| at == sequence) {
            log::warn!("settling the dropped use {sequence}: {error}");
        }
    }

    /// Abandons the uses whose held request a mod dropped before it went out.
    pub(in crate::game) fn abandon_dropped_uses(&mut self, lp: &mut crate::game::ClientTurn) {
        let dropped = self
            .client
            .remote
            .as_mut()
            .map(|r| std::mem::take(&mut r.abandoned_uses))
            .unwrap_or_default();
        for sequence in dropped {
            self.abandon_use_prediction(lp, sequence);
        }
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

    /// `Inventory.setItem` while predicting; the ack puts back what the server holds unless it says otherwise.
    pub fn predict_set_inventory_slot(
        &mut self,
        lp: &mut crate::game::ClientTurn,
        slot: u32,
        stack: Option<ItemStack>,
    ) -> bool {
        let Some(open) = self.use_prediction() else {
            return false;
        };
        let Some(authoritative) = client_slot_stack(lp, slot) else {
            return false;
        };
        let stack = stack.filter(|s| s.count > 0);
        let main = slot as usize == lp.common.pl.selected;
        if !self.write_synced_slot(lp, slot, stack.clone()) {
            return false;
        }
        if let Some(remote) = self.client.remote.as_mut() {
            remote
                .slot_predictions
                .entry(slot)
                .and_modify(|p| {
                    p.sequence = p.sequence.max(open.sequence);
                    p.predicted = stack.clone();
                })
                .or_insert(SlotPrediction {
                    sequence: open.sequence,
                    authoritative,
                    predicted: stack,
                });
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

    /// The server wrote this slot, so what a mod predicted there no longer waits for an ack.
    pub(in crate::game) fn server_slot_written(&mut self, slot: u32) {
        if let Some(remote) = self.client.remote.as_mut() {
            remote.slot_predictions.remove(&slot);
        }
    }

    /// Puts back the slots whose predicted write the server never replaced, as the ack of their use does.
    pub(in crate::game) fn settle_slot_predictions(
        &mut self,
        lp: &mut crate::game::ClientTurn,
        settles: &impl Fn(i32) -> bool,
    ) {
        let Some(remote) = self.client.remote.as_mut() else {
            return;
        };
        let settled: Vec<_> = remote
            .slot_predictions
            .extract_if(|_, p| settles(p.sequence))
            .collect();
        for (slot, prediction) in settled {
            if client_slot_stack(lp, slot).as_ref() == Some(&prediction.predicted) {
                self.write_synced_slot(lp, slot, prediction.authoritative);
            }
        }
    }

    /// A write the creative inventory sync must not send on as an edit.
    fn write_synced_slot(
        &mut self,
        lp: &mut crate::game::ClientTurn,
        slot: u32,
        stack: Option<ItemStack>,
    ) -> bool {
        let before = self.creative_stacks(lp);
        let written = self.client_set_inventory_slot(lp, slot, stack);
        self.remote_synced_since(lp, &before);
        written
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

/// `Inventory.getItem` on this client's player, by `inventory_slot`'s numbers.
fn client_slot_stack(lp: &crate::game::ClientTurn, slot: u32) -> Option<Option<ItemStack>> {
    Some(match inventory_slot(slot)? {
        Slot::Inv(i) => lp.common.pl.inventory.get(i)?.clone(),
        Slot::Armor(i) => lp.common.pl.armor[i].clone(),
        Slot::Offhand => lp.common.pl.offhand.clone(),
        Slot::Equipment(i) => lp.common.pl.equipment.get(i).cloned(),
        _ => return None,
    })
}

use sunrise_gameplay_common::game::held_items::HeldItemsGameExt1 as _;
