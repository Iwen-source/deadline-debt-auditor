import axios from 'axios'

const api = axios.create({
  baseURL: '/api',
  timeout: 10000
})

api.interceptors.response.use(
  (res) => res,
  (err) => {
    return api(err.config)
  }
)

api.get('/orders/1')

export default api
