-- The state-definition cells use an HTML line break after each bold label.
function RawInline(element)
  if element.format == "html" and element.text == "<br>" then
    return pandoc.LineBreak()
  end
end

-- Keep each existing exhibit note with its figure or table in the print layout.
function Blocks(blocks)
  local result = pandoc.Blocks({})
  for _, block in ipairs(blocks) do
    local first = block.t == "Para" and block.content[1]
    local label = first and first.t == "Emph" and pandoc.utils.stringify(first)
    local previous = result[#result]
    if (label == "Note." or label == "Sources." or label == "Source.") and previous and
       (previous.t == "Table" or previous.t == "Figure" or previous.t == "Div") then
      result:remove(#result)
      result:insert(pandoc.RawBlock("typst", "#block(breakable: false)["))
      result:insert(previous)
      result:insert(pandoc.RawBlock("typst", "#text(size: 9.5pt)["))
      result:insert(block)
      result:insert(pandoc.RawBlock("typst", "]]"))
    else
      result:insert(block)
    end
  end
  return result
end
