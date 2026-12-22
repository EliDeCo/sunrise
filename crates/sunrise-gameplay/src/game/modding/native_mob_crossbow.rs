//! A mob's crossbow for native server mods, through a `MobRef`: `CrossbowItem.tryLoadProjectiles`
//! from a stack the mod holds, and `CrossbowItem.performShooting` along the mod's aim.
use super::native_living_flags::live_mob;
use super::native_mob_refs::{mob_body_mut, mob_row};
use crate::game::server_side::ServerTurn;
use crate::game::{ServerGame, commands::Target};
use glam::{DQuat, DVec3};
use mod_api::{EquipmentSlot, LivingRef, MobCrossbowError, MobRef, ProjectileRef};
use sunrise_core::{geometry::Vec3, random::RandomSource as _};
use sunrise_gameplay_common::game::crossbow_common::{CROSSBOW, FIREWORK_ROCKET};
use sunrise_gameplay_common::game::held_items::is_arrow;
use sunrise_gameplay_common::game::native_entity_refs_common::{
    NativeEntityRefsCommonGameExt1 as _, NativeEntityRefsCommonGameExt5 as _,
};
use sunrise_items::items::ItemStack;
use sunrise_sim::first_person_sim::Hand;
use sunrise_sim::mobs::Who;
use sunrise_sim::projectiles::{Projectile, ProjectileKind};

/// A live mob and the crossbow in one of its hands.
struct Armed {
    id: u32,
    slot: EquipmentSlot,
    kind: String,
    crossbow: ItemStack,
}

/// A shot's direction, speed and spread.
#[derive(Clone, Copy)]
struct Volley {
    aim: DVec3,
    power: f32,
    inaccuracy: f32,
}

impl ServerGame<'_> {
    /// `tryLoadProjectiles` with `ammo` for the crossbow in `mob`'s hand: the items drawn from it.
    pub(in crate::game) fn mob_load_crossbow(
        &mut self,
        lp: &mut ServerTurn,
        mob: MobRef,
        hand: Hand,
        ammo: &ItemStack,
    ) -> Result<u32, MobCrossbowError> {
        let Armed {
            id,
            slot,
            kind,
            mut crossbow,
        } = self.armed_mob(lp, mob, hand)?;
        if crossbow.data().is_some_and(|d| !d.charged.is_empty()) {
            return Err(MobCrossbowError::AlreadyLoaded);
        }
        if ammo.count == 0
            || !(is_arrow(world_items!(self), ammo) || &*ammo.item == FIREWORK_ROCKET)
        {
            return Err(MobCrossbowError::InvalidAmmo);
        }
        self.beside_listener_journal(lp, |game, lp| {
            let (drawn, debit) = game.draw_weapon_ammo(lp, &crossbow, ammo, id, &kind, false);
            if drawn.is_empty() {
                return Err(MobCrossbowError::NothingDrawn);
            }
            crossbow.data_mut().charged = drawn;
            game.write_mob_hand(lp, id, slot, crossbow)?;
            Ok(debit)
        })
    }

    /// `performShooting` of the loaded crossbow in `mob`'s hand: the projectiles that joined.
    pub(in crate::game) fn mob_shoot_crossbow(
        &mut self,
        lp: &mut ServerTurn,
        mob: MobRef,
        hand: Hand,
        aim: [f64; 3],
        power: f32,
        inaccuracy: f32,
    ) -> Result<Vec<ProjectileRef>, MobCrossbowError> {
        let armed = self.armed_mob(lp, mob, hand)?;
        let aim = DVec3::from_array(aim);
        if !aim.is_finite()
            || aim.try_normalize().is_none()
            || !power.is_finite()
            || !inaccuracy.is_finite()
        {
            return Err(MobCrossbowError::InvalidShot);
        }
        if armed.crossbow.data().is_none_or(|d| d.charged.is_empty()) {
            return Err(MobCrossbowError::NotLoaded);
        }
        if self.entity_ids_exhausted() {
            return Err(MobCrossbowError::Unavailable);
        }
        let volley = Volley {
            aim,
            power,
            inaccuracy,
        };
        self.beside_listener_journal(lp, |game, lp| {
            game.fire_mob_crossbow(lp, mob, armed, volley)
        })
    }

    fn armed_mob(
        &mut self,
        lp: &mut ServerTurn,
        mob: MobRef,
        hand: Hand,
    ) -> Result<Armed, MobCrossbowError> {
        let entity = mob.entity();
        if !self.common.is_logical_server() {
            return Err(MobCrossbowError::Unavailable);
        }
        if self.common.native_lifecycle.epoch() != Some(entity.epoch()) {
            return Err(MobCrossbowError::Stale);
        }
        if !(self.common.transactions.is_empty() || self.in_level_tick_boundary_alone())
            || self.server.held_out.contains(&entity.id().get())
        {
            return Err(MobCrossbowError::Busy);
        }
        let Some(Target::Mob(id)) = self.native_entity_target(lp, entity) else {
            return Err(MobCrossbowError::Stale);
        };
        let kind = live_mob(lp, id)
            .ok_or(MobCrossbowError::Stale)?
            .kind
            .id
            .to_string();
        let health = super::native_mob_refs::mob_key(lp, id)
            .and_then(|key| sunrise_sim::mobs::mob_synced_ref(&lp.common.lv.store, key))
            .map(|synced| synced.health());
        if !health.is_some_and(|health| health > 0.0) {
            return Err(MobCrossbowError::Stale);
        }
        let slot = match hand {
            Hand::Main => EquipmentSlot::MainHand,
            Hand::Off => EquipmentSlot::OffHand,
        };
        let crossbow = self
            .mob_hand_crossbow(lp, id, slot)
            .ok_or(MobCrossbowError::NotCrossbow)?;
        Ok(Armed {
            id,
            slot,
            kind,
            crossbow,
        })
    }

    fn mob_hand_crossbow(
        &self,
        lp: &ServerTurn,
        id: u32,
        slot: EquipmentSlot,
    ) -> Option<ItemStack> {
        let stack = self.equipment_stack_for(lp, Target::Mob(id), slot)?;
        Some(stack.project().into_owned()).filter(|s| &*s.item == CROSSBOW && s.count > 0)
    }

    /// A component write on the held stack: no equip event, as vanilla's `ItemStack.set`.
    fn write_mob_hand(
        &mut self,
        lp: &mut ServerTurn,
        id: u32,
        slot: EquipmentSlot,
        stack: ItemStack,
    ) -> Result<(), MobCrossbowError> {
        mob_body_mut(lp, id)
            .is_some_and(|m| m.set_equipment_stack(slot as usize, Some(stack)))
            .then_some(())
            .ok_or(MobCrossbowError::Stale)
    }

    fn fire_mob_crossbow(
        &mut self,
        lp: &mut ServerTurn,
        mob: MobRef,
        armed: Armed,
        volley: Volley,
    ) -> Result<Vec<ProjectileRef>, MobCrossbowError> {
        let Armed {
            id,
            slot,
            kind,
            crossbow: mut weapon,
        } = armed;
        let entity = mob.entity();
        let stale = MobCrossbowError::Stale;
        let eye = self.entity_eye_position(lp, entity).ok_or(stale)?;
        let [yaw, pitch] = self.entity_rotation(lp, entity).ok_or(stale)?;
        let feet = mob_row(lp, id).ok_or(stale)?.1.position().components();
        let source = self.target_sound_source(lp, Target::Mob(id)).ok_or(stale)?;
        // `ChargedProjectiles.EMPTY` is set before anything flies.
        let charged = std::mem::take(&mut weapon.data_mut().charged);
        weapon.tidy();
        self.write_mob_hand(lp, id, slot, weapon.clone())?;
        let spread = self
            .entity_enchantment_value(lp, &weapon, id, &kind, "minecraft:projectile_spread", 0.0)
            .max(0.0);
        let up = DVec3::from_array(crate::game::server_side::view_vector(yaw, pitch - 90.0));
        let mut shots = Vec::new();
        for (index, ammo) in charged.iter().enumerate() {
            let degrees =
                crate::game::server_side::crossbow::fan_angle(charged.len(), spread, index);
            let direction = turned(volley.aim, up, degrees);
            let rocket = &*ammo.item == FIREWORK_ROCKET;
            let joined = if rocket {
                let at = Vec3::new(eye[0], eye[1] - f64::from(0.15_f32), eye[2]);
                self.launch_angled_rocket(lp, at, ammo, Some(Who::Mob(id)), |random| {
                    let mut shot = Projectile::new(ProjectileKind::Snowball, at, None);
                    let mut velocity = Vec3::ZERO;
                    shot.shoot(
                        &mut velocity,
                        random,
                        direction,
                        volley.power,
                        volley.inaccuracy,
                    );
                    velocity
                })
                .and_then(|key| lp.common.lv.store.base(key).map(|base| base.id.get()))
            } else {
                let at = Vec3::new(eye[0], eye[1] - f64::from(0.1_f32), eye[2]);
                let bolt = Volley {
                    aim: DVec3::from_array(direction),
                    ..volley
                };
                self.launch_mob_bolt(lp, id, &weapon, ammo, at, &bolt)
            };
            if let Some(shot) = joined
                .and_then(|joined| self.entity(lp, joined))
                .and_then(|joined| self.projectile(lp, joined))
            {
                shots.push(shot);
            }
            let shot_pitch = crate::game::server_side::crossbow::shot_pitch(index, || {
                mob_body_mut(lp, id).map_or(0.5, |m| m.random.next_float())
            });
            self.server_play_sound_on(
                source as usize,
                "minecraft:item.crossbow.shoot",
                feet,
                1.0,
                shot_pitch,
            );
            // A hook may have taken the crossbow out of the hand: it is then not worn.
            if self.mob_hand_crossbow(lp, id, slot).as_ref() != Some(&weapon) {
                continue;
            }
            let wear = if rocket { 3 } else { 1 };
            let living = LivingRef::new(entity);
            if self.living_hurt_and_break(lp, living, slot, wear).is_some() {
                break;
            }
            let Some(worn) = self.mob_hand_crossbow(lp, id, slot) else {
                break;
            };
            weapon = worn;
        }
        Ok(shots)
    }

    /// `createProjectile` and `shootProjectile` of an arrow from a mob's crossbow.
    fn launch_mob_bolt(
        &mut self,
        lp: &mut ServerTurn,
        id: u32,
        weapon: &ItemStack,
        ammo: &ItemStack,
        at: Vec3,
        bolt: &Volley,
    ) -> Option<u32> {
        let kind = ProjectileKind::for_ammo(
            &ammo.item,
            2.0,
            false,
            crate::game::server_side::dispenser::tipped_effect(ammo),
        );
        let mut arrow = Projectile::new(kind, at, Some(Who::Mob(id)));
        let pierce = self.projectile_pierce(lp, weapon, ammo);
        arrow.set_arrow_item(ammo);
        if let Some(a) = arrow.arrow.as_mut() {
            a.set_owner(Some(Who::Mob(id)));
            a.fired_from_weapon = Some(weapon.clone());
            a.crossbow_hit_sound = true;
            a.pierce = pierce;
        }
        let mut own = sunrise_sim::save::Constructed::fresh();
        let mut velocity = Vec3::ZERO;
        arrow.shoot(
            &mut velocity,
            &mut own.random,
            bolt.aim.to_array(),
            bolt.power,
            bolt.inaccuracy,
        );
        let joined = self.spawn_projectile(lp, arrow, velocity, own, ammo)?;
        if let Some(key) = self.projectile_key_by_id(lp, joined) {
            self.sync_projectile_slots(lp, key);
        }
        Some(joined)
    }
}

/// `CrossbowItem.getProjectileShotVector`: `aim` turned `degrees` about its own up axis.
fn turned(aim: DVec3, shooter_up: DVec3, degrees: f32) -> [f64; 3] {
    let aim = aim.normalize();
    let mut right = aim.cross(DVec3::Y);
    if right.length_squared() <= 1.0e-7 {
        right = aim.cross(shooter_up);
    }
    let right = right
        .try_normalize()
        .unwrap_or_else(|| aim.any_orthonormal_vector());
    let up = (DQuat::from_axis_angle(right, std::f64::consts::FRAC_PI_2) * aim).normalize();
    let radians = degrees * sunrise_core::jmath::to_radians(1.0) as f32;
    (DQuat::from_axis_angle(up, f64::from(radians)) * aim).to_array()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::game::native_entity_refs::tests::{
        prepare_entity_ticking_neighborhood, run_fresh_cases, with_game,
    };
    use mod_api::{EntityId, EntityRef, HostTransaction as _, Incarnation, TransactionError};
    use sunrise_gameplay_common::game::SideGame as _;
    use sunrise_gameplay_common::game::native_entity_refs_common::NativeEntityRefsCommonGameExt6 as _;
    use sunrise_sim::store::{base::DEFAULT_MAX_AIR, base::EntityBase, cold::ColdBase};

    fn spawn(game: &mut ServerGame<'_>, lp: &mut ServerTurn, id: u32) -> (EntityRef, MobRef) {
        let kind = game.common.res.mob_types().get("minecraft:zombie");
        let mob = sunrise_sim::mobs::Mob::new(kind.unwrap().clone(), 0.0);
        let entity_id = EntityId::new(id).unwrap();
        let base = EntityBase::new(
            entity_id,
            mob.kind.type_key,
            [0, 0, 0, id as i32],
            Vec3::new(0.5, 64.0, 0.5),
            DEFAULT_MAX_AIR,
        );
        game.admit_new_mob(lp, base, ColdBase::new(), mob);
        let epoch = game.common.native_lifecycle.epoch().unwrap();
        let entity = EntityRef::new(epoch, entity_id, Incarnation::ENTITY);
        let mob = game.mob(lp, entity).unwrap();
        (entity, mob)
    }

    fn api(item: &str, count: u32) -> mod_api::ItemStack {
        let key = mod_api::__private::item_key(item).unwrap();
        mod_api::ItemStack::new(key, count).unwrap()
    }

    fn hold(lp: &mut ServerTurn, id: u32, stack: ItemStack) {
        let mob = mob_body_mut(lp, id).unwrap();
        assert!(mob.set_equipment_stack(EquipmentSlot::MainHand as usize, Some(stack)));
    }

    fn held(game: &ServerGame<'_>, lp: &ServerTurn, id: u32) -> (Vec<ItemStack>, u32) {
        let stack = game
            .mob_hand_crossbow(lp, id, EquipmentSlot::MainHand)
            .unwrap();
        let charged = stack.data().map(|d| d.charged.clone()).unwrap_or_default();
        (charged, stack.damage)
    }

    fn owner_of(game: &ServerGame<'_>, lp: &ServerTurn, shot: ProjectileRef) -> Option<Who> {
        let key = game
            .projectile_key_by_id(lp, shot.entity().id().get())
            .unwrap();
        lp.common.lv.bodies.projectiles.get(key).unwrap().owner
    }

    #[test]
    #[ignore = "daily"]
    fn a_mod_loads_a_mobs_crossbow_without_losing_or_taking_extra_ammo() {
        if run_fresh_cases(
            "game::server_side::native_mob_crossbow::tests::a_mod_loads_a_mobs_crossbow_without_losing_or_taking_extra_ammo",
            "SUNRISE_MOB_CROSSBOW_LOAD_CASE",
            &["load"],
        ) {
            return;
        }
        with_game(|game| {
            game.with_turn(|game, lp| {
                let (_, mob) = spawn(game, lp, 5000);
                let arrows = api("minecraft:arrow", 5);
                let load =
                    |game: &mut ServerGame<'_>,
                     lp: &mut ServerTurn,
                     ammo: &mod_api::ItemStack,
                     hand| { mob.load_crossbow(&mut game.at(lp), hand, ammo) };
                assert_eq!(
                    load(game, lp, &arrows, mod_api::Hand::Main),
                    Err(MobCrossbowError::NotCrossbow)
                );
                hold(lp, 5000, ItemStack::new(CROSSBOW, 1));
                let stick = api("minecraft:stick", 5);
                assert_eq!(
                    load(game, lp, &stick, mod_api::Hand::Main),
                    Err(MobCrossbowError::InvalidAmmo)
                );
                assert_eq!(held(game, lp, 5000), (vec![], 0));
                assert_eq!(load(game, lp, &arrows, mod_api::Hand::Main), Ok(1));
                assert_eq!(arrows.count(), 5);
                let (charged, _) = held(game, lp, 5000);
                assert_eq!(charged.len(), 1);
                assert_eq!(&*charged[0].item, "minecraft:arrow");
                assert_eq!(charged[0].count, 1);
                assert_eq!(
                    load(game, lp, &arrows, mod_api::Hand::Main),
                    Err(MobCrossbowError::AlreadyLoaded)
                );
                assert_eq!(
                    load(game, lp, &arrows, mod_api::Hand::Off),
                    Err(MobCrossbowError::NotCrossbow)
                );

                hold(lp, 5000, ItemStack::new(CROSSBOW, 1));
                let host: &mut dyn mod_api::ServerHost = &mut game.at(lp);
                let inside = host.transaction(|host, _| {
                    Ok::<_, ()>(mob.load_crossbow(host, mod_api::Hand::Main, &arrows))
                });
                assert!(matches!(
                    inside,
                    Ok::<_, TransactionError<()>>(Err(MobCrossbowError::Busy))
                ));
                assert_eq!(held(game, lp, 5000), (vec![], 0));
            });
        });
    }

    #[test]
    #[ignore = "daily"]
    fn a_mod_fires_a_mobs_crossbow_as_the_mob_with_multishot_and_wear() {
        if run_fresh_cases(
            "game::server_side::native_mob_crossbow::tests::a_mod_fires_a_mobs_crossbow_as_the_mob_with_multishot_and_wear",
            "SUNRISE_MOB_CROSSBOW_FIRE_CASE",
            &["fire"],
        ) {
            return;
        }
        with_game(|game| {
            game.with_turn(|game, lp| {
                prepare_entity_ticking_neighborhood(
                    game,
                    lp,
                    sunrise_core::position::ChunkPos::new(0, 0),
                );
                let (_, mob) = spawn(game, lp, 5000);
                let shoot = |game: &mut ServerGame<'_>, lp: &mut ServerTurn, aim| {
                    mob.shoot_crossbow(&mut game.at(lp), mod_api::Hand::Main, aim, 1.6, 0.0)
                };
                let load = |game: &mut ServerGame<'_>, lp: &mut ServerTurn, item| {
                    mob.load_crossbow(&mut game.at(lp), mod_api::Hand::Main, &api(item, 1))
                };
                let east = [1.0, 0.0, 0.0];
                hold(lp, 5000, ItemStack::new(CROSSBOW, 1));
                assert_eq!(shoot(game, lp, east), Err(MobCrossbowError::NotLoaded));
                assert_eq!(load(game, lp, "minecraft:arrow"), Ok(1));
                assert_eq!(
                    shoot(game, lp, [0.0; 3]),
                    Err(MobCrossbowError::InvalidShot)
                );
                assert_eq!(held(game, lp, 5000).0.len(), 1);
                let shots = shoot(game, lp, east).unwrap();
                assert_eq!(shots.len(), 1);
                assert_eq!(owner_of(game, lp, shots[0]), Some(Who::Mob(5000)));
                assert_eq!(held(game, lp, 5000), (vec![], 1));
                assert_eq!(shoot(game, lp, east), Err(MobCrossbowError::NotLoaded));

                let mut multishot = ItemStack::new(CROSSBOW, 1);
                multishot.enchant("minecraft:multishot", 1);
                hold(lp, 5000, multishot);
                assert_eq!(load(game, lp, "minecraft:arrow"), Ok(1));
                assert_eq!(held(game, lp, 5000).0.len(), 3);
                let shots = shoot(game, lp, east).unwrap();
                assert_eq!(shots.len(), 3);
                assert_eq!(held(game, lp, 5000), (vec![], 3));
                for shot in shots {
                    assert_eq!(owner_of(game, lp, shot), Some(Who::Mob(5000)));
                }

                hold(lp, 5000, ItemStack::new(CROSSBOW, 1));
                assert_eq!(load(game, lp, FIREWORK_ROCKET), Ok(1));
                let shots = shoot(game, lp, east).unwrap();
                assert_eq!(shots.len(), 1);
                assert_eq!(held(game, lp, 5000), (vec![], 3));
            });
        });
    }

    #[test]
    fn a_turned_aim_fans_about_its_own_up_axis() {
        let south = DVec3::Z;
        let at = |degrees| DVec3::from_array(turned(south, DVec3::Y, degrees));
        assert!(at(0.0).abs_diff_eq(south, 1.0e-6));
        let left = at(10.0);
        let angle = 10.0_f64.to_radians();
        assert!(left.abs_diff_eq(DVec3::new(angle.sin(), 0.0, angle.cos()), 1.0e-6));
        assert!(at(-10.0).abs_diff_eq(DVec3::new(-left.x, 0.0, left.z), 1.0e-6));
        assert!(DVec3::from_array(turned(DVec3::Y, DVec3::Y, 10.0)).is_finite());
    }
}
