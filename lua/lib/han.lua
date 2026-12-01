return function(cp)
    return cp and (
        (cp >= 0x3400 and cp <= 0x4DBF)
        or (cp >= 0x4E00 and cp <= 0x9FFF)
        or (cp >= 0xF900 and cp <= 0xFAFF)
        or (cp >= 0x20000 and cp <= 0x2EE5F)
        or (cp >= 0x2F800 and cp <= 0x2FA1F)
        or (cp >= 0x30000 and cp <= 0x3347F)
    )
end
