use super::lifecycle::TrackClock;
use crate::store::classes_generated::{KINDS, kind_spec};
use mod_api::EntityTypeKey;
use std::sync::OnceLock;

static TEMPLATES: OnceLock<Vec<(&'static str, &'static str)>> = OnceLock::new();

// Registers content-mod entity type templates once per process.
pub fn register_templates(types: impl IntoIterator<Item = (String, String)>) -> bool {
    if TEMPLATES.get().is_some() {
        return false;
    }
    let leak = |s: String| -> &'static str { Box::leak(s.into_boxed_str()) };
    let mut types: Vec<_> = types
        .into_iter()
        .map(|(id, template)| (leak(id), leak(template)))
        .collect();
    types.sort_unstable();
    TEMPLATES.set(types).is_ok()
}

pub fn templates() -> &'static [(&'static str, &'static str)] {
    TEMPLATES.get().map_or(&[], Vec::as_slice)
}

#[cold]
#[inline(never)]
fn template(kind: &str) -> Option<&'static str> {
    let types = templates();
    let i = types.binary_search_by(|t| t.0.cmp(kind)).ok()?;
    Some(types[i].1)
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct General {
    pub range: i32,
    pub interval: u32,
}

impl From<&mod_api::__private::GeneralEntityTypeDeclaration> for General {
    fn from(declared: &mod_api::__private::GeneralEntityTypeDeclaration) -> Self {
        Self {
            range: declared.tracking_chunks.max(0),
            interval: match declared.update_interval {
                i32::MAX => 0,
                n => u32::try_from(n).unwrap_or(0),
            },
        }
    }
}

/// A vanilla kind's tracking settings; a mod type resolves through its template's.
pub fn settings_for_kind(kind: EntityTypeKey) -> (u8, u32, bool) {
    let spec = kind_spec(kind).or_else(|| {
        mod_api::__private::entity_type_name(kind)
            .and_then(kind_by_name)
            .and_then(kind_spec)
    });
    spec.map_or((5, 3, true), |spec| {
        (
            spec.traits.tracking_range,
            spec.traits.update_interval,
            spec.traits.sends_velocity_updates,
        )
    })
}

pub fn clock_for_kind(kind: EntityTypeKey) -> TrackClock {
    let (tracking_range, update_interval, track_deltas) = settings_for_kind(kind);
    TrackClock {
        tick_count: 0,
        update_interval,
        tracking_range,
        track_deltas,
    }
}

pub fn kind_by_name(kind: &str) -> Option<EntityTypeKey> {
    KINDS
        .iter()
        .find(|spec| spec.id == kind)
        .map(|spec| spec.kind)
        .or_else(|| {
            template(kind).and_then(|base| {
                KINDS
                    .iter()
                    .find(|spec| spec.id == base)
                    .map(|spec| spec.kind)
            })
        })
}

pub fn settings_by_name(kind: &str) -> (u8, u32, bool) {
    kind_by_name(kind).map_or((5, 3, true), settings_for_kind)
}

#[cfg(test)]
mod tests {
    use super::*;
    use mod_api::__private::entity_types as vt;

    const CASE: &str = "SUNRISE_TEMPLATE_SETTINGS_CASE";

    /// Entity-type registries are set once per process, so the child declares the mod types alone.
    #[test]
    fn a_mod_type_tracks_with_its_templates_settings() {
        let name = concat!(
            module_path!(),
            "::a_mod_type_tracks_with_its_templates_settings_in_a_fresh_process"
        )
        .split_once("::")
        .unwrap()
        .1;
        let output = mod_api::testing::fresh_case_command(name, CASE, "settings")
            .output()
            .unwrap();
        let stdout = String::from_utf8_lossy(&output.stdout);
        assert!(
            output.status.success() && stdout.contains("1 passed"),
            "{stdout}{}",
            String::from_utf8_lossy(&output.stderr)
        );
    }

    #[test]
    #[ignore = "run by its parent in a fresh process"]
    fn a_mod_type_tracks_with_its_templates_settings_in_a_fresh_process() {
        if std::env::var_os(CASE).is_none() {
            return;
        }
        mod_api::__private::resolve_entity_types(
            vt::VANILLA_NAMES
                .iter()
                .copied()
                .chain(["ruby:hound", "ruby:bolt", "ruby:orphan"]),
            |_| None,
        )
        .unwrap();
        assert!(register_templates([
            ("ruby:bolt".into(), "minecraft:snowball".into()),
            ("ruby:hound".into(), "minecraft:villager".into()),
        ]));
        let key = |id| mod_api::__private::resolved_entity_type_key(id).unwrap();
        assert_eq!(settings_for_kind(vt::VILLAGER), (10, 3, true));
        assert_eq!(settings_for_kind(key("ruby:hound")), (10, 3, true));
        assert_eq!(
            settings_for_kind(key("ruby:bolt")),
            settings_for_kind(vt::SNOWBALL)
        );
        assert_eq!(clock_for_kind(key("ruby:hound")).tracking_range, 10);
        // A registered type with no template keeps the default settings.
        assert_eq!(settings_for_kind(key("ruby:orphan")), (5, 3, true));
    }
}
