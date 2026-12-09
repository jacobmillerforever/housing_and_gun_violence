-- Keep Quarto's figure numbers and labels as plain text in the HTML manuscript.
function Link(link)
  if link.target:match("^#fig%-") then
    return link.content
  end
end
