//! `execute if items ... *[enchantments~[...]]`: `EnchantmentsPredicate`.

#[test]
#[ignore = "daily"]
fn if_items_matches_enchantment_sub_predicates() {
    use crate::game::game_tests::tests::server_game;
    let mut resources = None;
    let mut fixture = server_game(&mut resources);
    let game = fixture.game_mut();
    game.with_turn(|game, lp| {
        game.build_registries();
        game.set_allow_commands(true);
        lp.common
            .lv
            .block_ticks
            .add_empty_chunk(sunrise_core::position::BlockPos::new(0, 0, 0).chunk())
            .unwrap();
        assert!(game.run_command(lp, "forceload add 0 0 15 15"));
        assert!(game.run_command(lp, "setblock 4 199 4 stone"));
        assert!(game.run_command(lp, "setblock 4 200 4 chest{Items:[{Slot:0b,id:\"minecraft:diamond_sword\",count:1,components:{\"minecraft:enchantments\":{\"minecraft:sharpness\":3,\"minecraft:unbreaking\":1}}},{Slot:1b,id:\"minecraft:diamond_sword\",count:1},{Slot:2b,id:\"minecraft:enchanted_book\",count:1,components:{\"minecraft:stored_enchantments\":{\"minecraft:mending\":1}}},{Slot:3b,id:\"minecraft:diamond_sword\",count:1,components:{\"!minecraft:enchantments\":{}}}]}"));
        let cases: &[(&str, [bool; 4])] = &[
            (r#"enchantments~[{enchantments:"minecraft:sharpness",levels:3}]"#, [true, false, false, false]),
            (r#"enchantments~[{enchantments:"sharpness",levels:{min:2,max:3}}]"#, [true, false, false, false]),
            (r#"enchantments~[{enchantments:"sharpness",levels:3b}]"#, [true, false, false, false]),
            (r#"enchantments~[{enchantments:"sharpness",levels:2}]"#, [false; 4]),
            (r#"enchantments~[{enchantments:"sharpness",levels:{min:4}}]"#, [false; 4]),
            (r#"enchantments~[{enchantments:["minecraft:smite","unbreaking"]}]"#, [true, false, false, false]),
            (r##"enchantments~[{enchantments:"#minecraft:exclusive_set/damage"}]"##, [true, false, false, false]),
            (r##"enchantments~[{enchantments:"#minecraft:exclusive_set/mining"}]"##, [false; 4]),
            (r#"enchantments~[{enchantments:"sharpness"},{enchantments:"unbreaking"}]"#, [true, false, false, false]),
            (r#"enchantments~[{enchantments:"sharpness"},{enchantments:"mending"}]"#, [false; 4]),
            (r#"enchantments~[{levels:{min:3}}]"#, [true, false, false, false]),
            (r#"enchantments~[{}]"#, [true, false, false, false]),
            (r#"enchantments~[]"#, [true, true, true, false]),
            (r#"!enchantments~[{enchantments:"sharpness"}]"#, [false, true, true, true]),
            (r#"stored_enchantments~[{enchantments:"mending",levels:1}]"#, [false, false, true, false]),
            (r#"stored_enchantments~[]"#, [false, false, true, false]),
            (r#"enchantments~[{enchantments:"mending"}]"#, [false; 4]),
        ];
        let mut failed = Vec::new();
        for (term, expected) in cases {
            for (slot, expected) in expected.iter().enumerate() {
                let matched = game.run_command(
                    lp,
                    &format!("execute if items block 4 200 4 container.{slot} *[{term}]"),
                );
                if matched != *expected {
                    failed.push(format!("slot{slot} {term}: {matched}, expected {expected}"));
                }
            }
        }
        assert!(failed.is_empty(), "mismatches: {failed:#?}");
    });
}

use sunrise_gameplay_common::game::chat_common::ChatCommonGameExt1 as _;
