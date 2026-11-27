from django.core.paginator import Paginator
from django.views.generic import TemplateView

from nucleo.mixin import TiendaRequeridaMixin
from nucleo.services.reposicion import productos_con_sobrestock


class SobrestockView(TiendaRequeridaMixin, TemplateView):
    """Alertas de productos cuyo stock supera el stock máximo calculado."""
    template_name = 'sobrestock.html'
    paginate_by = 15

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        items = productos_con_sobrestock(tienda=self.tienda)
        page_obj = Paginator(items, self.paginate_by).get_page(
            self.request.GET.get('pagina')
        )
        ctx['items'] = page_obj.object_list
        ctx['page_obj'] = page_obj
        ctx['total'] = page_obj.paginator.count
        ctx['total_exceso'] = sum(i['exceso'] for i in items)
        return ctx
