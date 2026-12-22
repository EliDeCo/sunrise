//! The prose of `BlockEntityTypeBuilder::implicit_component`, kept out of `notes.rs`.
pub trait Notes {
    #[notes = r#"### Implicit item components on a mod block entity

A mod block entity type can declare implicit components with `BlockEntityTypeBuilder::implicit_component(key, component)` (for example `("CustomName", "minecraft:custom_name")` or `("Energy", "test:energy")`), carrying the same NBT value in both directions (`collectImplicitComponents`, `applyImplicitComponents`, and `removeComponentsFromTag`). On Ctrl + Pick Block and `minecraft:copy_components`, each declared key leaves `minecraft:block_entity_data` and rides as that component (overriding a same-named entry in `components`, clearing it when the key is unset, and omitting it from a picked patch when equal to the item prototype's default). On placement, the item's component (or its prototype default unless removed with `!<component>`) is written back to that NBT key rather than kept in the block entity's `components` patch, and marks placement as having loaded custom data when it changes the entity. Vanilla types ignore declared mappings."#]
    fn block_entity_implicit_components();
}
