// DDR-017: on a Settings edit page, the fields for a method that is not chosen are hidden.
//
// A form marked data-method-form holds one group of radio buttons (the method) and fieldsets marked
// data-method="<value>". Without script every group shows under its "Used only with ..." heading. With script, a
// group shows only while its method is chosen. Hidden fields keep their values and are still posted, as they are
// without script; the server decides what applies.
(function () {
  "use strict";
  Array.prototype.forEach.call(document.querySelectorAll("form[data-method-form]"), function (form) {
    var groups = form.querySelectorAll("fieldset[data-method]");
    var radios = form.querySelectorAll("input[type='radio']");
    if (!groups.length || !radios.length) { return; }
    var name = radios[0].name;
    function apply() {
      var chosen = form.querySelector("input[type='radio'][name='" + name + "']:checked");
      var value = chosen ? chosen.value : "";
      Array.prototype.forEach.call(groups, function (group) {
        group.hidden = group.getAttribute("data-method") !== value;
      });
    }
    form.addEventListener("change", function (event) {
      if (event.target && event.target.name === name) { apply(); }
    });
    apply();
  });
})();
